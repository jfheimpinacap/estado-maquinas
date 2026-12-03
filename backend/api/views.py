# backend/api/views.py
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, Case, When, IntegerField, F, Value, Exists, OuterRef, Prefetch, Subquery
from django.db.models.functions import Replace
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.utils import timezone

from rest_framework import viewsets, status
from rest_framework.decorators import api_view, permission_classes, action
from rest_framework.exceptions import APIException, MethodNotAllowed, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken

from decimal import Decimal
import re
from datetime import date as _date, datetime as _dt

from .models import (
    Maquinaria, Cliente, Obra, Arriendo, ArriendoItem,
    Documento, OrdenTrabajo, UserSecurity, DOC_TIPO
)
from .serializers import (
    MaquinariaSerializer, ClienteSerializer, ObraSerializer,
    ArriendoSerializer,
    DocumentoDetalleSerializer, OrdenTrabajoSerializer,
    UserSerializer
)
from .permissions import (
    CanEmitDocuments,
    IsAuthenticatedReadStaffWrite,
    IsStaffOrSuperUser,
    IsSuperUserOnly,
)
from .services.legacy_compatibility import MESSAGE, incompatible_rental_ids, rentals_for_machines
from .services.rental_writes import (
    create_singular_rental_with_item,
    create_singular_rental_with_item_and_order,
    validate_order_line_series,
    validate_singular_machine_selection,
)

class MultiMachineConflict(APIException):
    status_code = 409
    default_detail = {"code": "multi_machine_not_supported", "detail": MESSAGE}


def require_singular(rentals):
    if incompatible_rental_ids(rentals):
        raise MultiMachineConflict()


def reject_plural_fields(data, fields):
    errors = {key: ["Campo no admitido por la ruta singular."] for key in fields if key in data}
    if errors:
        raise ValidationError(errors)


def reject_snapshot_ids(lines):
    if isinstance(lines, list):
        for line in lines:
            if isinstance(line, dict):
                reject_plural_fields(line, ("maquinaria_id", "arriendo_item_id"))


MAX_FAILED = 5


def _active_rentals():
    """Legacy operational source for machinery that remains out on rent."""
    return Arriendo.objects.filter(estado__iexact="Activo")


class CriticalEntityViewSet(viewsets.ModelViewSet):
    """Base de contención: lectura autenticada, escritura interna y sin borrado."""

    permission_classes = [IsAuthenticatedReadStaffWrite]

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)

# Cliente “empresa” (usado en Bodega y OT RETI)
CLIENTE_EMPRESA = {
    "rut": "16.357.179-K",
    "razon_social": "Franz Heim SPA",
    "direccion": "Bodega 4061, Macul",
}


def _get_or_create_sec(u: User) -> UserSecurity:
    sec, _ = UserSecurity.objects.get_or_create(user=u)
    return sec


def _next_doc_number(tipo: str) -> str:
    """
    Genera un número correlativo simple por tipo de documento,
    devolviendo SIEMPRE 4 dígitos: "0001", "0002", etc.

    El prefijo visible (F/G) se arma en la vista/UI,
    NO se guarda dentro de 'numero'.
    """
    last = Documento.objects.filter(tipo=tipo).order_by("-id").first()
    if not last or not last.numero:
        return "0001"

    m = re.search(r"(\d+)$", str(last.numero))
    if not m:
        return "0001"

    n = int(m.group(1)) + 1
    return f"{n:04d}"


def _parse_date(val):
    if not val:
        return None
    if isinstance(val, _date) and not isinstance(val, _dt):
        return val
    if isinstance(val, _dt):
        return val.date()
    s = str(val).strip()
    if not s:
        return None
    try:
        return _date.fromisoformat(s[:10])
    except Exception:
        return None


def _get_or_create_cliente_empresa():
    rut = CLIENTE_EMPRESA["rut"]
    cli = Cliente.objects.filter(rut__iexact=rut).first()
    if not cli:
        cli = Cliente.objects.create(
            rut=CLIENTE_EMPRESA["rut"],
            razon_social=CLIENTE_EMPRESA["razon_social"],
            direccion=CLIENTE_EMPRESA["direccion"],
        )
        return cli

    # completar datos si faltan
    changed = False
    if not cli.razon_social:
        cli.razon_social = CLIENTE_EMPRESA["razon_social"]
        changed = True
    if not cli.direccion:
        cli.direccion = CLIENTE_EMPRESA["direccion"]
        changed = True
    if changed:
        cli.save(update_fields=["razon_social", "direccion"])
    return cli


def _resolve_or_create_obra(nombre: str, direccion: str | None = None):
    nom = (nombre or "").strip()
    if not nom:
        return None
    obra = Obra.objects.filter(nombre__iexact=nom).first()
    if obra:
        # si viene dirección y está vacía, la completamos
        if direccion and not obra.direccion:
            obra.direccion = direccion
            obra.save(update_fields=["direccion"])
        return obra
    return Obra.objects.create(nombre=nom, direccion=direccion or None)


def _infer_maquinaria_from_ot(ot: OrdenTrabajo):
    if ot.maquinaria_id:
        return ot.maquinaria
    det = getattr(ot, "detalle_lineas", None) or []
    for l in det:
        s = (l.get("serie") or "").strip()
        if s:
            return Maquinaria.objects.filter(serie__iexact=s).first()
    return None


def _infer_fechas_from_ot(ot: OrdenTrabajo):
    hoy = timezone.now().date()
    det = getattr(ot, "detalle_lineas", None) or []
    if not det:
        return hoy, hoy
    l0 = det[0] or {}
    desde = _parse_date(l0.get("desde")) or hoy
    hasta = _parse_date(l0.get("hasta")) or desde
    return desde, hasta


def _infer_periodo_from_ot(ot: OrdenTrabajo):
    det = getattr(ot, "detalle_lineas", None) or []
    if not det:
        return "Dia"
    u = (det[0].get("unidad") or "Dia").strip()
    if u not in ("Dia", "Semana", "Mes"):
        return "Dia"
    return u


def _ensure_arriendo_for_ot(ot: OrdenTrabajo):
    """
    Si una OT de arriendo/traslado no tiene arriendo asociado,
    crea uno “mínimo” para habilitar emisión de GD/FACT.
    """
    if ot.arriendo_id:
        return ot.arriendo

    cliente = ot.cliente
    if not cliente:
        return None

    maq = _infer_maquinaria_from_ot(ot)
    desde, hasta = _infer_fechas_from_ot(ot)
    periodo = _infer_periodo_from_ot(ot)

    obra_obj = None
    if getattr(ot, "obra_nombre", None):
        obra_obj = _resolve_or_create_obra(ot.obra_nombre, getattr(ot, "direccion", None))

    tarifa = ot.monto_neto or Decimal("0")

    arr = Arriendo.objects.create(
        cliente=cliente,
        maquinaria=maq,
        obra=obra_obj,
        fecha_inicio=desde,
        fecha_termino=hasta,
        periodo=periodo,
        tarifa=tarifa,
        estado="Activo",
    )

    ot.arriendo = arr
    ot.save(update_fields=["arriendo"])
    return arr


# =======================
#   Maquinarias
# =======================
class MaquinariaViewSet(CriticalEntityViewSet):
    queryset = Maquinaria.objects.all()
    serializer_class = MaquinariaSerializer

    def get_object(self):
        machine = super().get_object()
        if self.action in ("retrieve", "update", "partial_update"):
            require_singular(rentals_for_machines(Maquinaria.objects.filter(pk=machine.pk)))
        return machine

    def list(self, request, *args, **kwargs):
        q = (request.GET.get("query") or "").strip()
        qs = self.get_queryset()
        if q:
            qs = (
                qs.filter(
                    Q(serie__iexact=q)
                    | Q(marca__icontains=q)
                    | Q(modelo__icontains=q)
                )
                .annotate(
                    serie_match=Case(
                        When(serie__iexact=q, then=1),
                        default=0,
                        output_field=IntegerField(),
                    )
                )
                .order_by("-serie_match", "marca", "modelo")
            )

        require_singular(rentals_for_machines(qs))
        active = Arriendo.objects.filter(maquinaria_id=OuterRef("pk"), estado="Activo").order_by("-fecha_inicio")
        qs = qs.annotate(legacy_work=Subquery(active.values("obra__nombre")[:1]))
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @action(
        detail=True,
        methods=["get"],
        url_path="participaciones-sombra",
        permission_classes=[IsStaffOrSuperUser],
    )
    def participaciones_sombra(self, request, pk=None):
        if not settings.ENABLE_ARRIENDO_ITEM_SHADOW_READ:
            return Response(status=status.HTTP_404_NOT_FOUND)

        maquinaria = self.get_object()
        items = (
            ArriendoItem.objects.filter(maquinaria_id=maquinaria.pk)
            .order_by("pk")
            .values("pk", "arriendo_id", "maquinaria_id", "arriendo__maquinaria_id")
        )
        return Response({
            "maquinaria_id": maquinaria.pk,
            "fuente": "ArriendoItem",
            "cobertura_completa_demostrada": False,
            "participaciones_sombra": [
                {
                    "arriendo_item_id": item["pk"],
                    "arriendo_id": item["arriendo_id"],
                    "maquinaria_id": item["maquinaria_id"],
                    "maquinaria_legacy_id": item["arriendo__maquinaria_id"],
                    "coincide_con_fk_legacy": (
                        item["arriendo__maquinaria_id"] == item["maquinaria_id"]
                    ),
                }
                for item in items
            ],
        })

    @action(
        detail=True,
        methods=["get"],
        permission_classes=[IsStaffOrSuperUser],
    )
    def historial(self, request, pk=None):
        try:
            maq = Maquinaria.objects.get(pk=pk)
        except Maquinaria.DoesNotExist:
            return Response({"detail": "Maquinaria no encontrada"}, status=404)

        require_singular(rentals_for_machines(Maquinaria.objects.filter(pk=maq.pk)))
        arriendos = (
            Arriendo.objects.filter(maquinaria=maq)
            .select_related("obra")
            .prefetch_related(Prefetch("documentos", queryset=Documento.objects.order_by("-fecha_emision", "-pk")[:1],
                                      to_attr="latest_docs"))
            .order_by("-fecha_inicio", "-id")
        )

        historial = []
        for arr in arriendos:
            doc = next(iter(arr.latest_docs), None)
            doc_label = (
                f"{doc.get_tipo_display()} {doc.numero}" if doc else "—"
            )
            historial.append(
                {
                    "documento": doc_label,
                    "fecha_inicio": arr.fecha_inicio,
                    "fecha_termino": arr.fecha_termino,
                    "obra": arr.obra.nombre if arr.obra_id else "—",
                }
            )
        return Response(historial, status=200)


# =======================
#   Clientes
# =======================
class ClienteViewSet(CriticalEntityViewSet):
    queryset = Cliente.objects.all()
    serializer_class = ClienteSerializer

    def list(self, request, *args, **kwargs):
        q = (request.GET.get("query") or "").strip()
        qs = self.get_queryset()
        if q:
            if q.isdigit():
                normalized = Replace(
                    Replace(F("rut"), Value("."), Value("")),
                    Value("-"),
                    Value(""),
                )
                qs = qs.annotate(rut_norm=normalized).filter(
                    rut_norm__startswith=q
                )
            else:
                qs = qs.filter(
                    Q(razon_social__icontains=q) | Q(rut__icontains=q)
                )
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)


# =======================
#   Obras
# =======================
class ObraViewSet(CriticalEntityViewSet):
    queryset = Obra.objects.all()
    serializer_class = ObraSerializer


# =======================
#   Arriendos
# =======================
class ArriendoViewSet(CriticalEntityViewSet):
    queryset = Arriendo.objects.all()
    serializer_class = ArriendoSerializer

    def list(self, request, *args, **kwargs):
        if not settings.ENABLE_ARRIENDO_ITEM_SHADOW_READ:
            require_singular(self.filter_queryset(self.get_queryset()))
        return super().list(request, *args, **kwargs)

    def get_object(self):
        rental = super().get_object()
        if self.action != "retrieve" or not settings.ENABLE_ARRIENDO_ITEM_SHADOW_READ:
            require_singular(Arriendo.objects.filter(pk=rental.pk))
        return rental

    def get_queryset(self):
        queryset = super().get_queryset()
        if (
            self.request.method == "GET"
            and settings.ENABLE_ARRIENDO_ITEM_SHADOW_READ
        ):
            return queryset.prefetch_related(
                Prefetch("items", queryset=ArriendoItem.objects.order_by("pk"))
            )
        return queryset

    def create(self, request, *args, **kwargs):
        reject_plural_fields(request.data, ("cliente_id", "obra_id", "condiciones_comunes", "lineas",
                                           "maquinaria_id", "arriendo_item_id", "detalle_lineas"))
        raw_requested = request.data.get("crear_arriendo_item", False)
        if raw_requested is False:
            try:
                Maquinaria.objects.get(pk=request.data.get("maquinaria"))
            except Maquinaria.DoesNotExist:
                return Response({"error": "Maquinaria no encontrada"}, status=404)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        requested = serializer.validated_data.pop("crear_arriendo_item", False)
        machine_ids = serializer.validated_data.pop("maquinaria_ids", None)

        if requested:
            if not settings.ENABLE_SINGULAR_ARRIENDO_ITEM_WRITE:
                return Response(
                    {"detail": "La escritura compatible singular no está habilitada."},
                    status=400,
                )
            machine = validate_singular_machine_selection(machine_ids)
            legacy_machine = serializer.validated_data.pop("maquinaria", None)
            if legacy_machine is None or legacy_machine.pk != machine.pk:
                return Response(
                    {"maquinaria": ["Debe coincidir con la PK singular seleccionada."]},
                    status=400,
                )
            rental = create_singular_rental_with_item(
                machine=machine,
                rental_data=serializer.validated_data,
            )
            output = self.get_serializer(rental)
            headers = self.get_success_headers(output.data)
            return Response(output.data, status=status.HTTP_201_CREATED, headers=headers)

        serializer.save()
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)


# =======================
#   Documentos (consulta)
# =======================
class DocumentoViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsStaffOrSuperUser]
    serializer_class = DocumentoDetalleSerializer
    queryset = (
        Documento.objects.select_related(
            "cliente", "arriendo", "obra_origen", "obra_destino", "relacionado_con"
        ).prefetch_related("relaciones_inversas")
    )

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()
        tipo = (request.GET.get("tipo") or "").upper().strip()
        numero = (request.GET.get("numero") or "").strip()
        cliente = (request.GET.get("cliente") or "").strip()
        desde = request.GET.get("desde")
        hasta = request.GET.get("hasta")

        if tipo in dict(DOC_TIPO):
            qs = qs.filter(tipo=tipo)
        if numero:
            qs = qs.filter(numero__icontains=numero)
        if cliente:
            qs = qs.filter(
                Q(cliente__razon_social__icontains=cliente)
                | Q(cliente__rut__icontains=cliente)
            )
        if desde:
            qs = qs.filter(fecha_emision__gte=desde)
        if hasta:
            qs = qs.filter(fecha_emision__lte=hasta)

        qs = qs.order_by("-fecha_emision", "-id")
        page = self.paginate_queryset(qs)
        if page is not None:
            ser = self.get_serializer(page, many=True)
            return self.get_paginated_response(ser.data)
        ser = self.get_serializer(qs, many=True)
        return Response(ser.data)


class OrdenTrabajoViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action == "emitir":
            return [CanEmitDocuments()]
        if self.action == "destroy":
            return [IsSuperUserOnly()]
        if self.action in (
            "create",
            "update",
            "partial_update",
            "estado_arriendos",
            "estado_bodega",
        ):
            return [IsStaffOrSuperUser()]
        return [IsAuthenticated()]

    serializer_class = OrdenTrabajoSerializer
    queryset = (
        OrdenTrabajo.objects.select_related(
            "cliente", "arriendo", "maquinaria", "factura", "guia"
        )
    )


    def get_object(self):
        order = super().get_object()
        if order.arriendo_id:
            require_singular(Arriendo.objects.filter(pk=order.arriendo_id))
        return order

    def perform_update(self, serializer):
        rental = serializer.validated_data.get("arriendo")
        if rental:
            require_singular(Arriendo.objects.filter(pk=rental.pk))
        reject_snapshot_ids(serializer.validated_data.get("detalle_lineas"))
        super().perform_update(serializer)

    def _has_emitted_documents(self, ot):
        document_ids = {doc_id for doc_id in (ot.guia_id, ot.factura_id) if doc_id}
        if not document_ids:
            return False

        pending_ids = set(document_ids)
        while pending_ids:
            related_ids = set(
                Documento.objects.filter(relacionado_con_id__in=pending_ids)
                .values_list("id", flat=True)
            )
            new_ids = related_ids - document_ids
            if not new_ids:
                break
            document_ids.update(new_ids)
            pending_ids = new_ids

        return Documento.objects.filter(id__in=document_ids).exists()

    def destroy(self, request, *args, **kwargs):
        ot = self.get_object()
        if self._has_emitted_documents(ot):
            return Response(
                {
                    "detail": (
                        "No se puede eliminar la Orden de Trabajo porque tiene "
                        "documentos emitidos asociados."
                    ),
                    "code": "ot_has_emitted_documents",
                },
                status=status.HTTP_409_CONFLICT,
            )
        return super().destroy(request, *args, **kwargs)

    def _enrich_ot_rows(self, queryset, base_data):
        filas = []
        for ot, row in zip(queryset, base_data):
            cli = ot.cliente
            maq = ot.maquinaria

            rut = cli.rut if cli else ""
            razon = cli.razon_social if cli else ""
            serie_principal = maq.serie if maq else ""

            series_lineas = []
            det = getattr(ot, "detalle_lineas", None) or []
            try:
                for l in det:
                    s = (l.get("serie") or "").strip()
                    if s and s not in series_lineas:
                        series_lineas.append(s)
            except Exception:
                pass

            oc_attr = getattr(ot, "orden_compra", None)
            if oc_attr:
                oc = str(oc_attr)
            else:
                oc = ""
                obs = getattr(ot, "observaciones", "") or ""
                m = re.search(r"OC:\s*(.+)", obs)
                if m:
                    oc = m.group(1).strip()

            vendedor = getattr(ot, "vendedor", "") or ""

            r = dict(row)
            r.setdefault("cliente_nombre", razon)
            r.setdefault("cliente_razon_social", razon)
            r.setdefault("cliente_razon", razon)

            r["rut_cliente"] = rut
            r["cliente_rut"] = rut
            r["rut"] = rut

            r["serie"] = serie_principal
            r["maquinaria_serie"] = serie_principal

            r["series_maquinas"] = series_lineas
            r["series"] = series_lineas

            r["orden_compra"] = oc
            r["oc"] = oc
            r["vendedor"] = vendedor

            r.setdefault("fecha_emision_doc", getattr(ot, "fecha_emision_doc", None))

            filas.append(r)
        return filas

    def create(self, request, *args, **kwargs):
        data = request.data or {}

        reject_plural_fields(data, ("cliente_id", "obra_id", "condiciones_comunes", "arriendo_item_id", "maquinaria_id"))
        reject_snapshot_ids(data.get("detalle_lineas"))
        reject_snapshot_ids(data.get("lineas"))
        tipo_raw = (data.get("tipo") or "ALTA").upper()
        tipo = "RETI" if tipo_raw == "RETIRO" else tipo_raw

        compatible_write_requested = data.get("crear_arriendo_item", False)
        if type(compatible_write_requested) is not bool:
            return Response(
                {"crear_arriendo_item": ["Debe ser un booleano JSON."]}, status=400
            )
        if "maquinaria_ids" in data and not compatible_write_requested:
            return Response(
                {"maquinaria_ids": ["Solo se admite con crear_arriendo_item=true."]},
                status=400,
            )
        if compatible_write_requested:
            if not settings.ENABLE_SINGULAR_ARRIENDO_ITEM_WRITE:
                return Response(
                    {"detail": "La escritura compatible singular no está habilitada."},
                    status=400,
                )
            if tipo != "ALTA":
                return Response(
                    {"detail": "La escritura compatible singular solo admite OT ALTA."},
                    status=400,
                )
            if data.get("arriendo_id") or data.get("arriendo"):
                return Response(
                    {"detail": "La escritura compatible singular requiere un arriendo nuevo."},
                    status=400,
                )

        lineas = data.get("lineas") or []
        if not isinstance(lineas, list) or len(lineas) == 0:
            return Response(
                {"detail": "Debes indicar al menos una máquina en 'lineas'."},
                status=400,
            )

        selected_machine = None
        series_lineas = [validate_order_line_series(line) for line in lineas]
        if compatible_write_requested:
            selected_machine = validate_singular_machine_selection(
                data.get("maquinaria_ids"), lineas
            )

        meta_cliente = data.get("meta_cliente") or ""
        meta_obra = data.get("meta_obra") or ""
        meta_direccion = data.get("meta_direccion") or ""
        meta_contactos = data.get("meta_contactos") or ""
        meta_oc = data.get("meta_orden_compra") or ""
        meta_fecha_emision = data.get("meta_fecha_emision") or ""
        observaciones = data.get("observaciones") or ""

        arriendo_id = data.get("arriendo_id") or data.get("arriendo") or None

        arr = None
        maquinaria_principal = None
        if arriendo_id:
            try:
                arr = (
                    Arriendo.objects.select_related("maquinaria", "obra", "cliente")
                    .get(pk=arriendo_id)
                )
            except Arriendo.DoesNotExist:
                return Response(
                    {"detail": f"Arriendo asociado (id={arriendo_id}) no encontrado."},
                    status=400,
                )
            require_singular(Arriendo.objects.filter(pk=arr.pk))
            if arr.maquinaria_id:
                maquinaria_principal = arr.maquinaria

            if not meta_obra and arr.obra_id:
                meta_obra = arr.obra.nombre
            if not meta_direccion and arr.obra_id and arr.obra.direccion:
                meta_direccion = arr.obra.direccion

        if tipo == "RETI" and not arr:
            return Response(
                {
                    "detail": (
                        "Para una OT de tipo Retiro debes indicar el arriendo asociado. "
                        "Usa el botón 'Retiro' desde Estado de arriendo de máquinas."
                    )
                },
                status=400,
            )

        # ---------- Resolver cliente ----------
        cli = None
        if tipo == "RETI":
            # RETI = siempre cliente empresa
            cli = _get_or_create_cliente_empresa()
        elif meta_cliente:
            m = re.search(r"\d{1,3}(?:\.\d{3}){2}-[\dkK]", meta_cliente)
            if m:
                rut = m.group(0)
                cli = Cliente.objects.filter(rut__iexact=rut).first()

            if not cli:
                cli = Cliente.objects.filter(
                    Q(razon_social__icontains=meta_cliente)
                    | Q(rut__icontains=meta_cliente)
                ).first()

        if not cli:
            return Response(
                {
                    "detail": (
                        "No se pudo identificar el cliente. "
                        "Selecciona un cliente desde la lista para que coincida con la base de datos."
                    )
                },
                status=400,
            )

        # ---------- Procesar líneas / totales ----------
        detalle_lineas = []
        total_neto = Decimal("0")
        total_iva = Decimal("0")
        total_total = Decimal("0")

        for l, serie in zip(lineas, series_lineas):
            if not serie:
                continue

            unidad = l.get("unidad") or "Dia"
            try:
                cantidad = int(l.get("cantidadPeriodo") or 0)
            except (TypeError, ValueError):
                cantidad = 0

            desde = l.get("desde") or None
            hasta = l.get("hasta") or None

            # Valores monetarios
            valor = Decimal(str(l.get("valor") or "0") or "0")
            flete = Decimal(str(l.get("flete") or "0") or "0")
            tipo_flete = l.get("tipoFlete") or ""

            # En RETI no cobramos arriendo/flete (solo movimiento)
            if tipo == "RETI":
                valor = Decimal("0")
                flete = Decimal("0")

            neto = valor + flete
            iva = (neto * Decimal("0.19")).quantize(Decimal("0.01"))
            total = neto + iva

            total_neto += neto
            total_iva += iva
            total_total += total

            maq = Maquinaria.objects.filter(serie__iexact=serie).first()
            if maq and maquinaria_principal is None:
                maquinaria_principal = maq

            detalle_lineas.append(
                {
                    "serie": serie,
                    "unidad": unidad,
                    "cantidadPeriodo": cantidad,
                    "desde": desde,
                    "hasta": hasta,
                    "valor": float(valor),
                    "flete": float(flete),
                    "tipoFlete": tipo_flete,
                    "neto": float(neto),
                    "iva": float(iva),
                    "total": float(total),
                }
            )

        if not detalle_lineas:
            return Response(
                {"detail": "Debes indicar al menos una máquina con serie válida."},
                status=400,
            )

        # ---------- Tipo comercial / facturable ----------
        tipo_comercial = None
        if tipo in ("ALTA", "PROL"):
            tipo_comercial = "A"
        elif tipo == "SERV":
            tipo_comercial = "V"
        elif tipo in ("TRAS", "RETI"):
            tipo_comercial = "T"

        es_facturable = (tipo == "SERV")

        # ---------- Parsear fecha_emision_doc ----------
        fecha_emision_doc = _parse_date(meta_fecha_emision)

        extra_kwargs = {}
        if hasattr(OrdenTrabajo, "orden_compra"):
            extra_kwargs["orden_compra"] = meta_oc
        if hasattr(OrdenTrabajo, "vendedor"):
            extra_kwargs["vendedor"] = data.get("vendedor") or ""
        if hasattr(OrdenTrabajo, "fecha_emision_doc"):
            extra_kwargs["fecha_emision_doc"] = fecha_emision_doc
        if arr:
            extra_kwargs["arriendo"] = arr

        # ✅ Si es ALTA/PROL y NO viene arriendo_id, lo creamos aquí
        if tipo in ("ALTA", "PROL") and not arr:
            desde = _parse_date(detalle_lineas[0].get("desde")) or timezone.now().date()
            hasta = _parse_date(detalle_lineas[0].get("hasta")) or desde
            periodo = detalle_lineas[0].get("unidad") or "Dia"
            if periodo not in ("Dia", "Semana", "Mes"):
                periodo = "Dia"

            # tarifa: usa el "valor" del equipo (sin flete)
            try:
                tarifa = Decimal(str(lineas[0].get("valor") or "0") or "0")
            except Exception:
                tarifa = Decimal("0")

            if compatible_write_requested:
                with transaction.atomic():
                    obra_obj = (
                        _resolve_or_create_obra(meta_obra, meta_direccion)
                        if meta_obra
                        else None
                    )
                    arr, ot = create_singular_rental_with_item_and_order(
                        machine=selected_machine,
                        rental_data={
                            "cliente": cli,
                            "obra": obra_obj,
                            "fecha_inicio": desde,
                            "fecha_termino": hasta,
                            "periodo": periodo,
                            "tarifa": tarifa,
                            "estado": "Activo",
                        },
                        order_data={
                            "estado": "PEND",
                            "tipo_comercial": tipo_comercial,
                            "cliente": cli,
                            "direccion": meta_direccion,
                            "obra_nombre": meta_obra,
                            "contactos": meta_contactos,
                            "detalle_lineas": detalle_lineas,
                            "monto_neto": total_neto,
                            "monto_iva": total_iva,
                            "monto_total": total_total,
                            "observaciones": observaciones,
                            "es_facturable": es_facturable,
                            **extra_kwargs,
                        },
                    )
                ser = self.get_serializer(ot)
                data_resp = self._enrich_ot_rows([ot], [ser.data])[0]
                return Response(data_resp, status=201)

            obra_obj = _resolve_or_create_obra(meta_obra, meta_direccion) if meta_obra else None
            arr = Arriendo.objects.create(
                maquinaria=maquinaria_principal,
                cliente=cli,
                obra=obra_obj,
                fecha_inicio=desde,
                fecha_termino=hasta,
                periodo=periodo,
                tarifa=tarifa,
                estado="Activo",
            )
            extra_kwargs["arriendo"] = arr

        ot = OrdenTrabajo.objects.create(
            tipo=tipo,
            estado="PEND",
            tipo_comercial=tipo_comercial,
            cliente=cli,
            maquinaria=maquinaria_principal,
            direccion=meta_direccion,
            obra_nombre=meta_obra,
            contactos=meta_contactos,
            detalle_lineas=detalle_lineas,
            monto_neto=total_neto,
            monto_iva=total_iva,
            monto_total=total_total,
            observaciones=observaciones,
            es_facturable=es_facturable,
            **extra_kwargs,
        )

        if meta_oc and not hasattr(OrdenTrabajo, "orden_compra"):
            texto = (ot.observaciones or "").strip()
            if texto:
                texto += "\n"
            texto += f"OC: {meta_oc}"
            ot.observaciones = texto
            ot.save(update_fields=["observaciones"])

        ser = self.get_serializer(ot)
        data_resp = self._enrich_ot_rows([ot], [ser.data])[0]
        return Response(data_resp, status=201)

    def list(self, request, *args, **kwargs):
        qs = self.get_queryset()

        solo_pend = (
            (request.GET.get("solo_pendientes") or "")
            .lower()
            .strip()
            in ("1", "true", "t", "yes", "y")
        )
        if solo_pend:
            qs = qs.filter(estado="PEND")

        solo_fact = (
            (request.GET.get("solo_facturacion_pendiente") or "")
            .lower()
            .strip()
            in ("1", "true", "t", "yes", "y")
        )
        if solo_fact:
            qs = qs.filter(
                estado="PEND",
                es_facturable=True,
                factura__isnull=True,
            )

        require_singular(Arriendo.objects.filter(pk__in=qs.values("arriendo_id")))
        qs = qs.order_by("-fecha_creacion")
        page = self.paginate_queryset(qs)
        if page is not None:
            ser = self.get_serializer(page, many=True)
            data = self._enrich_ot_rows(page, list(ser.data))
            return self.get_paginated_response(data)

        ser = self.get_serializer(qs, many=True)
        data = self._enrich_ot_rows(qs, list(ser.data))
        return Response(data)

    @action(detail=True, methods=["post"], url_path="emitir")
    def emitir(self, request, pk=None):
        ot = self.get_object()
        data = request.data or {}

        tipo_doc = (data.get("tipo_documento") or "").upper().strip()
        accion_raw = str(data.get("accion") or "").lower().strip()
        facturable_flag = data.get("facturable", None)
        has_facturable = "facturable" in data

        acciones_factura = ("facturar", "emitir_factura", "factura")
        acciones_gd_facturable = (
            "guia_facturable",
            "emitir_guia_facturable",
            "gd_facturable",
        )
        acciones_gd_no_facturable = (
            "guia_no_facturable",
            "emitir_guia_no_facturable",
            "gd_no_facturable",
            "gd_retiro",
            "retiro",
        )

        if has_facturable and not isinstance(facturable_flag, bool):
            return Response(
                {"detail": "facturable debe ser un booleano JSON."}, status=400
            )

        facturable_por_accion = None
        if accion_raw in acciones_gd_facturable:
            facturable_por_accion = True
        elif accion_raw in acciones_gd_no_facturable:
            facturable_por_accion = False

        if (
            facturable_por_accion is not None
            and has_facturable
            and facturable_flag is not facturable_por_accion
        ):
            return Response(
                {"detail": "accion y facturable contienen instrucciones contradictorias."},
                status=400,
            )

        if facturable_por_accion is not None:
            facturable_flag = facturable_por_accion

        if not tipo_doc:
            if accion_raw in acciones_factura:
                tipo_doc = "FACT"
            elif facturable_por_accion is not None:
                tipo_doc = "GD"

        if tipo_doc not in ("FACT", "GD"):
            return Response(
                {"detail": "tipo_documento inválido. Debe ser 'GD' o 'FACT'."},
                status=400,
            )

        fecha_emision = getattr(ot, "fecha_emision_doc", None) or timezone.now().date()

        # ------- FACT -------
        if tipo_doc == "FACT":
            hoy = fecha_emision
            cliente = ot.cliente
            if not cliente:
                return Response({"detail": "La orden no tiene cliente asociado."}, status=400)

            if ot.tipo == "SERV":
                arr = ot.arriendo
                if arr is None:
                    maq = _infer_maquinaria_from_ot(ot)
                    fecha_desde, fecha_hasta = _infer_fechas_from_ot(ot)

                    arr = Arriendo.objects.create(
                        cliente=cliente,
                        maquinaria=maq,
                        obra=None,
                        fecha_inicio=fecha_desde,
                        fecha_termino=fecha_hasta,
                        periodo="Dia",
                        tarifa=ot.monto_neto or Decimal("0"),
                        estado="Terminado",
                    )
                    ot.arriendo = arr
                    ot.save(update_fields=["arriendo"])
            else:
                if not ot.arriendo_id:
                    return Response(
                        {
                            "detail": (
                                "La orden no tiene arriendo asociado; "
                                "no se puede facturar todavía."
                            )
                        },
                        status=400,
                    )

            arr = ot.arriendo
            numero = _next_doc_number("FACT")
            with transaction.atomic():
                fact = Documento.objects.create(
                    tipo="FACT",
                    numero=numero,
                    fecha_emision=hoy,
                    monto_neto=ot.monto_neto or 0,
                    monto_iva=ot.monto_iva or 0,
                    monto_total=ot.monto_total or 0,
                    arriendo=arr,
                    cliente=cliente,
                    obra_destino=arr.obra if arr and arr.obra_id else None,
                    relacionado_con=ot.guia if ot.guia_id else None,
                )

                ot.factura = fact
                ot.estado = "PROC"
                ot.es_facturable = False
                ot.fecha_cierre = timezone.now()
                ot.save(update_fields=["factura", "estado", "es_facturable", "fecha_cierre"])

            ser = self.get_serializer(ot)
            data_resp = self._enrich_ot_rows([ot], [ser.data])[0]
            return Response(data_resp, status=200)

        # ------- GD -------
        if ot.guia_id:
            return Response({"detail": "La orden ya tiene una guía asociada."}, status=400)

        # ✅ si falta arriendo en ALTA/PROL/TRAS lo creamos (para que nunca falle emitir GD)
        if not ot.arriendo_id:
            if ot.tipo in ("ALTA", "PROL", "TRAS"):
                arr = _ensure_arriendo_for_ot(ot)
                if not arr:
                    return Response({"detail": "No se pudo crear arriendo asociado automáticamente."}, status=400)
            else:
                return Response(
                    {"detail": "La orden no tiene arriendo asociado; no se puede emitir una guía todavía."},
                    status=400,
                )

        arr = ot.arriendo
        cliente = ot.cliente or (arr.cliente if arr and arr.cliente_id else None)
        if not cliente:
            return Response({"detail": "La orden no tiene cliente asociado."}, status=400)

        numero = _next_doc_number("GD")

        es_gd_facturable = facturable_flag is True
        es_retiro = (ot.tipo == "RETI")  # ✅ retiro solo cuando es RETI

        if es_gd_facturable:
            monto_neto = ot.monto_neto or Decimal("0")
            monto_iva = ot.monto_iva or Decimal("0")
            monto_total = ot.monto_total or Decimal("0")
        else:
            monto_neto = Decimal("0")
            monto_iva = Decimal("0")
            monto_total = Decimal("0")

        if ot.tipo == "ALTA":
            obra_origen = None
            obra_destino = arr.obra if arr and arr.obra_id else None
        elif ot.tipo == "TRAS":
            obra_origen = None
            obra_destino = arr.obra if arr and arr.obra_id else None
        elif ot.tipo == "RETI":
            obra_origen = arr.obra if arr and arr.obra_id else None
            obra_destino = None
        else:
            obra_origen = arr.obra if arr and arr.obra_id else None
            obra_destino = None

        with transaction.atomic():
            gd = Documento.objects.create(
                tipo="GD",
                numero=numero,
                fecha_emision=fecha_emision,
                monto_neto=monto_neto,
                monto_iva=monto_iva,
                monto_total=monto_total,
                arriendo=arr,
                cliente=cliente,
                obra_origen=obra_origen,
                obra_destino=obra_destino,
                es_retiro=es_retiro,
            )

            ot.guia = gd

            if ot.tipo == "RETI":
                ot.es_facturable = False
                ot.estado = "PROC"
                ot.fecha_cierre = timezone.now()

                arr.estado = "Terminado"
                arr.fecha_termino = fecha_emision
                arr.save(update_fields=["estado", "fecha_termino"])

                if arr.maquinaria_id:
                    maq = arr.maquinaria
                    maq.estado = "Disponible"
                    maq.save(update_fields=["estado"])
            else:
                if es_gd_facturable:
                    ot.es_facturable = True
                    ot.estado = "PEND"
                else:
                    ot.es_facturable = False
                    ot.estado = "PROC"

            ot.save(update_fields=["guia", "es_facturable", "estado", "fecha_cierre"])

        ser = self.get_serializer(ot)
        data_resp = self._enrich_ot_rows([ot], [ser.data])[0]
        return Response(data_resp, status=200)

    @action(detail=False, methods=["get"], url_path="estado-arriendos")
    def estado_arriendos(self, request):
        q = (request.GET.get("query") or "").strip()

        candidates = _active_rentals()
        if q:
            matches = Maquinaria.objects.filter(Q(marca__icontains=q) | Q(modelo__icontains=q) | Q(serie__icontains=q))
            candidates = candidates.filter(Q(cliente__razon_social__icontains=q) | Q(cliente__rut__icontains=q)
                                           | Q(pk__in=rentals_for_machines(matches)))
        require_singular(candidates)
        arr_qs = (
            _active_rentals().select_related("cliente", "maquinaria", "obra")
            .prefetch_related(
                Prefetch("documentos", queryset=Documento.objects.order_by("-fecha_emision", "-pk"),
                         to_attr="recent_docs"),
                Prefetch("ordenes", queryset=OrdenTrabajo.objects.select_related("guia", "factura")
                         .order_by("-fecha_creacion", "-pk")[:1], to_attr="latest_orders"),
            )
            .filter(maquinaria_id__isnull=False)
        )

        if q:
            arr_qs = arr_qs.filter(
                Q(cliente__razon_social__icontains=q)
                | Q(cliente__rut__icontains=q)
                | Q(maquinaria__marca__icontains=q)
                | Q(maquinaria__modelo__icontains=q)
                | Q(maquinaria__serie__icontains=q)
            )

        def _label(doc):
            if not doc:
                return ""
            if doc.tipo == "FACT":
                pref = "F"
            elif doc.tipo == "GD":
                pref = "G"
            else:
                pref = doc.get_tipo_display()[0]
            return f"{pref}{doc.numero}"

        filas = []
        for arr in arr_qs.order_by("id"):
            if not arr.recent_docs:
                continue

            ot = next(iter(arr.latest_orders), None)

            # ✅ preferimos lo que está asociado a la OT (consistencia con toasts)
            gd = ot.guia if ot and ot.guia_id else (
                next((doc for doc in arr.recent_docs if doc.tipo == "GD" and not doc.es_retiro), None)
            )
            fact = ot.factura if ot and ot.factura_id else (
                next((doc for doc in arr.recent_docs if doc.tipo == "FACT"), None)
            )

            if not gd and not fact:
                # no hay nada relevante que mostrar
                continue

            ultimo_mov = gd or fact
            if not ultimo_mov:
                continue

            doc_label = _label(ultimo_mov)
            doc_tipo = ultimo_mov.tipo
            doc_numero = ultimo_mov.numero
            doc_fecha = ultimo_mov.fecha_emision

            factura_label = _label(fact) if fact else ""
            factura_numero = fact.numero if fact else None
            factura_fecha = fact.fecha_emision if fact else None

            if ot:
                pref_ot = ot.tipo_comercial or (ot.tipo[:1] if ot.tipo else "OT")
                folio_ot = f"{pref_ot}{str(ot.id).zfill(4)}"
                oc = getattr(ot, "orden_compra", "") or ""
                vendedor = getattr(ot, "vendedor", "") or ""
                ot_tipo = ot.tipo
            else:
                folio_ot = ""
                oc = ""
                vendedor = ""
                ot_tipo = ""

            filas.append(
                {
                    "id": arr.id,  # id del arriendo
                    "documento": doc_label or "—",
                    "doc_tipo": doc_tipo,
                    "doc_numero": doc_numero,
                    "doc_fecha": doc_fecha,
                    "factura": factura_label,
                    "factura_numero": factura_numero,
                    "factura_fecha": factura_fecha,
                    "marca": arr.maquinaria.marca if arr.maquinaria_id else "",
                    "modelo": arr.maquinaria.modelo if arr.maquinaria_id else "",
                    "altura": getattr(arr.maquinaria, "altura", None) if arr.maquinaria_id else None,
                    "serie": arr.maquinaria.serie if arr.maquinaria_id else "",
                    "desde": arr.fecha_inicio,
                    "hasta": arr.fecha_termino,
                    "cliente": arr.cliente.razon_social if arr.cliente_id else "",
                    "rut_cliente": arr.cliente.rut if arr.cliente_id else "",
                    "obra": arr.obra.nombre if arr.obra_id else "",
                    "ot_id": ot.id if ot else None,
                    "ot_folio": folio_ot,
                    "orden_compra": oc,
                    "vendedor": vendedor,
                    "ot_tipo": ot_tipo,
                }
            )

        return Response(filas, status=200)

    @action(detail=False, methods=["get"], url_path="estado-bodega")
    def estado_bodega(self, request):
        q = (request.GET.get("query") or "").strip()
        candidates = Maquinaria.objects.filter(estado__iexact="Disponible")
        if q:
            candidates = candidates.filter(Q(marca__icontains=q) | Q(modelo__icontains=q) | Q(serie__icontains=q))
        require_singular(rentals_for_machines(candidates))
        active_rental = _active_rentals().filter(maquinaria_id=OuterRef("pk"))
        latest_rental = Arriendo.objects.filter(maquinaria_id=OuterRef("pk")).order_by("-fecha_inicio", "-pk")
        latest_docs = Documento.objects.filter(arriendo__maquinaria_id=OuterRef("pk")).order_by("-fecha_emision", "-pk")
        maq_qs = candidates.filter(~Exists(active_rental)).annotate(
            last_work=Subquery(latest_rental.values("obra__nombre")[:1]),
            return_id=Subquery(latest_docs.filter(tipo="GD", es_retiro=True).values("pk")[:1]),
            invoice_id=Subquery(latest_docs.filter(tipo="FACT").values("pk")[:1]),
        ).order_by("marca", "modelo", "serie")
        documents = Documento.objects.filter(
            Q(pk__in=maq_qs.values("return_id")) | Q(pk__in=maq_qs.values("invoice_id"))
        ).prefetch_related(
            Prefetch("ot_guias", queryset=OrdenTrabajo.objects.order_by("-fecha_creacion", "-pk")[:1],
                     to_attr="latest_orders")
        ).in_bulk()

        def _label(doc):
            if not doc:
                return ""
            if doc.tipo == "GD":
                pref = "G"
            elif doc.tipo == "FACT":
                pref = "F"
            else:
                pref = doc.get_tipo_display()[0]
            return f"{pref}{doc.numero}"

        filas = []
        for maq in maq_qs:
            gd_retiro = documents.get(maq.return_id)
            fact = documents.get(maq.invoice_id)
            doc_label = _label(gd_retiro)
            doc_fecha = gd_retiro.fecha_emision if gd_retiro else None
            doc_numero = gd_retiro.numero if gd_retiro else None
            doc_tipo = gd_retiro.tipo if gd_retiro else None

            factura_label = _label(fact) if fact else ""
            factura_numero = fact.numero if fact else None
            factura_fecha = fact.fecha_emision if fact else None

            ot_retiro = next(iter(gd_retiro.latest_orders), None) if gd_retiro else None
            if ot_retiro:
                pref_ot = ot_retiro.tipo_comercial or (ot_retiro.tipo[:1] if ot_retiro.tipo else "OT")
                folio_ot = f"{pref_ot}{str(ot_retiro.id).zfill(4)}"
                oc = getattr(ot_retiro, "orden_compra", "") or ""
                vendedor = getattr(ot_retiro, "vendedor", "") or ""
                ot_tipo = ot_retiro.tipo
                ot_id = ot_retiro.id
            else:
                folio_ot = ""
                oc = ""
                vendedor = ""
                ot_tipo = ""
                ot_id = None

            obra_nombre = maq.last_work or ""

            filas.append(
                {
                    "id": maq.id,
                    "marca": maq.marca,
                    "modelo": maq.modelo or "",
                    "altura": getattr(maq, "altura", None),
                    "serie": maq.serie or "",
                    "cliente": CLIENTE_EMPRESA["razon_social"],
                    "rut_cliente": CLIENTE_EMPRESA["rut"],
                    "obra": obra_nombre,
                    "desde": None,
                    "hasta": None,
                    "documento": doc_label,
                    "doc_tipo": doc_tipo,
                    "doc_numero": doc_numero,
                    "doc_fecha": doc_fecha,
                    "factura": factura_label,
                    "factura_numero": factura_numero,
                    "factura_fecha": factura_fecha,
                    "ot_id": ot_id,
                    "ot_folio": folio_ot,
                    "orden_compra": oc,
                    "vendedor": vendedor,
                    "ot_tipo": ot_tipo,
                }
            )

        return Response(filas, status=200)


# =======================
#   Auth & Users
# =======================
@api_view(["POST"])
@permission_classes([IsSuperUserOnly])
def register(request):
    username = (request.data.get("username") or "").strip()
    password = request.data.get("password") or ""
    email = (request.data.get("email") or "").strip() or None
    if not username or not password:
        return Response({"detail": "Usuario y contraseña son requeridos."}, status=400)
    if User.objects.filter(username__iexact=username).exists():
        return Response({"detail": "El usuario ya existe."}, status=400)
    user = User.objects.create_user(
        username=username, password=password, email=email, is_staff=False
    )
    _get_or_create_sec(user)
    return Response({"id": user.id, "username": user.username, "email": user.email}, status=201)


@api_view(["POST"])
@permission_classes([AllowAny])
def login(request):
    username = (request.data.get("username") or "").strip()
    password = (request.data.get("password") or "")
    if not username or not password:
        return Response({"detail": "Usuario y contraseña son requeridos."}, status=400)

    user = User.objects.filter(username__iexact=username).first()
    if user:
        sec = _get_or_create_sec(user)
        if sec.is_locked:
            return Response({"detail": 'Cuenta bloqueada. Use "Recuperar clave".'}, status=403)

    user = authenticate(username=username, password=password)
    if user is None:
        u = User.objects.filter(username__iexact=username).first()
        if u:
            sec = _get_or_create_sec(u)
            sec.failed_attempts += 1
            if sec.failed_attempts >= MAX_FAILED:
                sec.is_locked = True
                sec.locked_at = timezone.now()
            sec.save(update_fields=["failed_attempts", "is_locked", "locked_at"])
        return Response({"detail": "Credenciales inválidas."}, status=400)

    sec = _get_or_create_sec(user)
    if sec.is_locked:
        return Response({"detail": 'Cuenta bloqueada. Use "Recuperar clave".'}, status=403)

    if sec.failed_attempts:
        sec.failed_attempts = 0
        sec.save(update_fields=["failed_attempts"])

    refresh = RefreshToken.for_user(user)
    data = {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
        "user": {
            "id": user.id,
            "username": user.username,
            "is_staff": user.is_staff,
            "is_superuser": user.is_superuser,
        },
    }
    return Response(data, status=200)


@api_view(["POST"])
@permission_classes([AllowAny])
def recover_start(request):
    email = (request.data.get("email") or "").strip()
    username = (request.data.get("username") or "").strip()

    if not email and not username:
        return Response({"detail": "Falta correo electrónico."}, status=400)

    return Response({"detail": "Si el correo existe, se enviarán instrucciones."}, status=200)


class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.order_by("id")
    serializer_class = UserSerializer
    permission_classes = [IsSuperUserOnly]
