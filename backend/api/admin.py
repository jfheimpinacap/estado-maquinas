from django import forms
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef, Q, Subquery
from django.contrib import admin
from django.contrib.auth.models import User, Group
from django.contrib.auth.admin import UserAdmin, GroupAdmin

from .services.legacy_compatibility import MESSAGE, incompatible_rental_ids, rental_is_incompatible, rentals_for_machines
from .admin_site import admin_site
from .models import (
    Cliente, Maquinaria, Obra, Arriendo,
    Documento, OrdenTrabajo, UserSecurity
)

# =======================
# Inlines
# =======================

class ProtectedInlineMixin:
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

class DocumentoInline(ProtectedInlineMixin, admin.TabularInline):
    model = Documento
    extra = 0
    fields = ("tipo", "numero", "fecha_emision", "monto_total", "relacionado_con", "es_retiro")
    show_change_link = True

class ArriendoInlineForMaquinaria(ProtectedInlineMixin, admin.TabularInline):
    model = Arriendo
    extra = 0
    fields = ("cliente", "obra", "fecha_inicio", "fecha_termino", "periodo", "tarifa", "estado")
    autocomplete_fields = ("cliente", "obra")
    show_change_link = True

class ArriendoInlineForObra(ProtectedInlineMixin, admin.TabularInline):
    model = Arriendo
    extra = 0
    fields = ("maquinaria", "cliente", "fecha_inicio", "fecha_termino", "periodo", "tarifa", "estado")
    autocomplete_fields = ("maquinaria", "cliente")
    show_change_link = True

class ArriendoInlineForCliente(ProtectedInlineMixin, admin.TabularInline):
    model = Arriendo
    extra = 0
    fields = ("maquinaria", "obra", "fecha_inicio", "fecha_termino", "periodo", "tarifa", "estado")
    autocomplete_fields = ("maquinaria", "obra")
    show_change_link = True


# =======================
# ModelAdmin
# =======================
class NoCriticalDeletionAdminMixin:
    """Impide borrado individual y masivo, incluso para superusuarios."""

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


class RentalNavigationMixin:
    """Block singular inlines that would display incomplete rental coverage."""

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        if obj and self.has_view_or_change_permission(request, obj):
            if incompatible_rental_ids(self.related_rentals(obj)):
                raise PermissionDenied(MESSAGE)
        return super().change_view(request, object_id, form_url, extra_context)


class MaquinariaAdmin(RentalNavigationMixin, NoCriticalDeletionAdminMixin, admin.ModelAdmin):
    list_display = ("marca", "modelo", "serie", "categoria", "estado", "obra_actual", "anio")
    list_filter = ("categoria", "estado", "anio")
    search_fields = ("serie", "marca", "modelo")
    ordering = ("marca", "modelo", "serie")
    inlines = (ArriendoInlineForMaquinaria,)
    fieldsets = (
        ("Identificación", {"fields": ("marca", "modelo", "serie")}),
        ("Especificaciones", {"fields": ("categoria", "descripcion", "altura", "anio", "tonelaje", "carga")}),
        ("Estado", {"fields": ("estado",)}),
    )

    def related_rentals(self, obj):
        return rentals_for_machines(Maquinaria.objects.filter(pk=obj.pk))

    def get_queryset(self, request):
        machines = super().get_queryset(request)
        blocked = incompatible_rental_ids(rentals_for_machines(machines))
        affected = Arriendo.objects.filter(pk__in=blocked).filter(
            Q(maquinaria_id=OuterRef("pk")) | Q(items__maquinaria_id=OuterRef("pk"))
        )
        current = Arriendo.objects.filter(maquinaria_id=OuterRef("pk"), estado="Activo").order_by("-fecha_inicio", "-pk")
        return machines.annotate(incompatible=Exists(affected), current_work=Subquery(current.values("obra__nombre")[:1]))

    @admin.display(description="Obra actual")
    def obra_actual(self, obj):
        if obj.incompatible:
            return MESSAGE
        return obj.current_work if obj.current_work is not None else "Bodega"


class ClienteAdmin(RentalNavigationMixin, NoCriticalDeletionAdminMixin, admin.ModelAdmin):
    def related_rentals(self, obj):
        return Arriendo.objects.filter(cliente=obj)


    list_display = ("razon_social", "rut", "telefono", "correo_electronico", "forma_pago")
    search_fields = ("razon_social", "rut")
    list_filter = ("forma_pago",)
    inlines = (ArriendoInlineForCliente,)
    ordering = ("razon_social",)


class ObraAdmin(RentalNavigationMixin, NoCriticalDeletionAdminMixin, admin.ModelAdmin):
    def related_rentals(self, obj):
        return Arriendo.objects.filter(obra=obj)


    list_display = ("nombre", "contacto_nombre", "contacto_telefono", "contacto_email", "direccion")
    search_fields = ("nombre", "contacto_email")
    inlines = (ArriendoInlineForObra,)
    ordering = ("nombre",)


class SingularRentalAdminMixin:
    @admin.display(description="Maquinaria")
    def legacy_machine(self, obj):
        return MESSAGE if obj.incompatible else obj.maquinaria

    def get_queryset(self, request):
        rows = super().get_queryset(request)
        field = "pk" if self.model is Arriendo else "arriendo_id"
        blocked = incompatible_rental_ids(Arriendo.objects.filter(pk__in=rows.values(field)))
        return rows.select_related("maquinaria").annotate(
            incompatible=Exists(Arriendo.objects.filter(pk__in=blocked, pk=OuterRef(field)))
        )

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.incompatible:
            return tuple(field.name for field in self.model._meta.fields)
        return super().get_readonly_fields(request, obj)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and not (obj and obj.incompatible)


class ArriendoAdmin(SingularRentalAdminMixin, NoCriticalDeletionAdminMixin, admin.ModelAdmin):
    class ArriendoChangeForm(forms.ModelForm):
        class Meta:
            model = Arriendo
            fields = "__all__"

        def clean_maquinaria(self):
            maquinaria = self.cleaned_data.get("maquinaria")
            if not self.instance.pk:
                return maquinaria

            item_machine_ids = list(
                self.instance.items.values_list("maquinaria_id", flat=True)
            )
            if not item_machine_ids:
                return maquinaria

            current_id = self.instance.maquinaria_id
            requested_id = maquinaria.pk if maquinaria else None
            if len(item_machine_ids) != 1 or item_machine_ids[0] != current_id:
                raise forms.ValidationError(
                    "Los ítems existentes no coinciden de forma singular con la FK "
                    "legacy; no se modificó la cabecera."
                )
            if requested_id != current_id:
                raise forms.ValidationError(
                    "No se puede cambiar ni borrar la maquinaria de un arriendo que "
                    "ya tiene ítems."
                )
            return maquinaria

    form = ArriendoChangeForm
    list_display = ("id", "legacy_machine", "cliente", "obra", "fecha_inicio", "fecha_termino", "periodo", "tarifa", "estado")
    list_filter = ("estado", "periodo", "obra")
    search_fields = ("maquinaria__serie", "cliente__razon_social", "obra__nombre")
    autocomplete_fields = ("maquinaria", "cliente", "obra")
    date_hierarchy = "fecha_inicio"
    inlines = (DocumentoInline,)
    ordering = ("-fecha_inicio", "-id")


class DocumentoAdmin(NoCriticalDeletionAdminMixin, admin.ModelAdmin):
    list_display = ("tipo", "numero", "cliente", "fecha_emision", "monto_total", "relacionado_con", "es_retiro")
    list_filter = ("tipo", "fecha_emision", "es_retiro")
    search_fields = ("numero", "cliente__razon_social")
    autocomplete_fields = ("arriendo", "cliente", "relacionado_con", "obra_origen", "obra_destino")
    date_hierarchy = "fecha_emision"
    ordering = ("-fecha_emision", "-id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class OrdenTrabajoAdmin(SingularRentalAdminMixin, NoCriticalDeletionAdminMixin, admin.ModelAdmin):
    class OrderForm(forms.ModelForm):
        def clean_arriendo(self):
            rental = self.cleaned_data.get("arriendo")
            if rental and rental_is_incompatible(rental.pk):
                raise forms.ValidationError(MESSAGE)
            return rental

        def clean_detalle_lineas(self):
            lines = self.cleaned_data.get("detalle_lineas")
            if isinstance(lines, list) and any(
                isinstance(line, dict) and ("arriendo_item_id" in line or "maquinaria_id" in line)
                for line in lines
            ):
                raise forms.ValidationError("La captura de IDs está reservada al escritor interno.")
            return lines

    form = OrderForm
    list_display = ("id", "tipo", "estado", "cliente", "legacy_machine", "es_facturable", "factura", "guia", "fecha_creacion")
    list_filter = ("tipo", "estado", "es_facturable")
    search_fields = ("cliente__razon_social", "maquinaria__serie")
    autocomplete_fields = ("cliente", "maquinaria", "arriendo", "factura", "guia")
    date_hierarchy = "fecha_creacion"
    ordering = ("-fecha_creacion", "-id")


class UserSecurityAdmin(admin.ModelAdmin):
    list_display = ("user", "failed_attempts", "is_locked", "locked_at")
    list_filter = ("is_locked",)
    search_fields = ("user__username",)

# =======================
# Registro en AdminSite propio
# =======================
admin_site.register(Maquinaria, MaquinariaAdmin)
admin_site.register(Cliente, ClienteAdmin)
admin_site.register(Obra, ObraAdmin)
admin_site.register(Arriendo, ArriendoAdmin)
admin_site.register(Documento, DocumentoAdmin)
admin_site.register(OrdenTrabajo, OrdenTrabajoAdmin)
admin_site.register(UserSecurity, UserSecurityAdmin)

# Auth (con Django Admin estándar)
admin_site.register(User, UserAdmin)
admin_site.register(Group, GroupAdmin)
