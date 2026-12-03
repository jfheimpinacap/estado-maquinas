from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from api.models import Arriendo, ArriendoItem, Cliente, Documento, Maquinaria, OrdenTrabajo
from api.services.legacy_compatibility import incompatible_rental_ids


@override_settings(ENABLE_ARRIENDO_ITEM_SHADOW_READ=False, ENABLE_SINGULAR_ARRIENDO_ITEM_WRITE=False)
class LegacyGuardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = User.objects.create_superuser("root032")
        cls.customer = Cliente.objects.create(razon_social="P032", rut="32-0")
        cls.machine = Maquinaria.objects.create(marca="Equipo A", serie="A032")
        cls.extra = Maquinaria.objects.create(marca="Equipo B", serie="B032")
        cls.rental = cls.make_rental()
        cls.item = ArriendoItem.objects.create(arriendo=cls.rental, maquinaria=cls.machine)
        cls.lines = [{"maquinaria_id": cls.machine.pk, "arriendo_item_id": cls.item.pk, "serie": None}]
        cls.order = OrdenTrabajo.objects.create(arriendo=cls.rental, cliente=cls.customer, tipo="ALTA",
                                                detalle_lineas=cls.lines)

    @classmethod
    def make_rental(cls):
        return Arriendo.objects.create(maquinaria=cls.machine, cliente=cls.customer,
                                       fecha_inicio="2026-10-01", tarifa="100.00", periodo="Dia")

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(self.root)

    def assert_rejected(self, method, path, data=None, expected=409):
        with CaptureQueriesContext(connection) as queries:
            response = getattr(self.api, method)(path, data=data, format="json")
        self.assertEqual(response.status_code, expected, (path, response.data))
        if expected == 409:
            self.assertEqual(response.data["code"], "multi_machine_not_supported")
        writes = [q["sql"] for q in queries if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
        self.assertEqual(writes, [])

    def test_capture_blocks_legacy_writes_and_reads(self):
        rental = f"/arriendos/{self.rental.pk}"
        order = f"/ordenes/{self.order.pk}"
        for method in ("put", "patch"):
            self.assert_rejected(method, rental, {"estado": "Suspendido"})
            self.assert_rejected(method, order, {"arriendo": None, "detalle_lineas": []})
        self.assert_rejected("delete", order)
        for kind in ("ALTA", "RETI", "PROL", "TRAS"):
            self.assert_rejected("post", "/ordenes", {"tipo": kind, "arriendo_id": self.rental.pk,
                                                      "lineas": [{"serie": "A032"}]})
        for kind in ("ALTA", "RETI"):
            OrdenTrabajo.objects.filter(pk=self.order.pk).update(tipo=kind)
            self.assert_rejected("post", order + "/emitir", {"tipo_documento": "GD"})
        for url in (rental, order, "/arriendos", "/ordenes", "/ordenes/estado-arriendos", "/ordenes/estado-bodega"):
            self.assert_rejected("get", url)
        legacy = OrdenTrabajo.objects.create(cliente=self.customer, tipo="ALTA")
        self.assert_rejected("patch", f"/ordenes/{legacy.pk}", {"arriendo": self.rental.pk})

    def test_new_input_is_rejected_even_with_valid_legacy_fields(self):
        for field in ("cliente_id", "obra_id", "lineas", "condiciones_comunes", "arriendo_item_id"):
            self.assert_rejected("post", "/arriendos", {"maquinaria": self.machine.pk, field: None}, 400)
        for field in ("maquinaria_id", "arriendo_item_id"):
            self.assert_rejected("post", "/ordenes", {"lineas": [{"serie": "A032", field: 1}]}, 400)

    def test_filtered_reads_include_nonrepresentative_machine_even_without_documents(self):
        ArriendoItem.objects.create(arriendo=self.rental, maquinaria=self.extra)
        for path in ("/maquinarias?query=B032", f"/maquinarias/{self.extra.pk}",
                     f"/maquinarias/{self.extra.pk}/historial", "/ordenes/estado-arriendos?query=B032",
                     "/ordenes/estado-bodega?query=B032"):
            self.assert_rejected("get", path)
        for path in ("/maquinarias", "/ordenes/estado-arriendos", "/ordenes/estado-bodega"):
            self.assertEqual(self.api.get(path, {"query": "sin-coincidencias"}).status_code, 200)
        with override_settings(ENABLE_ARRIENDO_ITEM_SHADOW_READ=True):
            self.assert_rejected("patch", f"/arriendos/{self.rental.pk}", {"estado": "Suspendido"})
            self.assert_rejected("get", f"/maquinarias/{self.extra.pk}/historial")
            self.assertEqual(self.api.get(f"/maquinarias/{self.extra.pk}/participaciones-sombra").status_code, 200)

    def test_persisted_row_count_and_exact_linked_ids(self):
        legacy = self.make_rental()
        item = ArriendoItem.objects.create(arriendo=legacy, maquinaria=self.machine)
        wrong_links = [dict(self.lines[0]), {"arriendo_item_id": item.pk, "maquinaria_id": self.extra.pk},
                       {"arriendo_item_id": str(item.pk), "maquinaria_id": self.machine.pk}]
        OrdenTrabajo.objects.create(arriendo=legacy, cliente=self.customer, tipo="ALTA", detalle_lineas=wrong_links)
        duplicate = self.make_rental()
        for _ in range(2):
            ArriendoItem.objects.create(arriendo=duplicate, maquinaria=self.machine)
        mismatch = self.make_rental()
        ArriendoItem.objects.create(arriendo=mismatch, maquinaria=self.extra)
        missing = self.make_rental()
        Arriendo.objects.filter(pk=missing.pk).update(maquinaria=None)
        ArriendoItem.objects.create(arriendo=missing, maquinaria=self.machine)
        with self.assertNumQueries(2):
            blocked = incompatible_rental_ids(Arriendo.objects.all())
        self.assertEqual(blocked, {self.rental.pk, duplicate.pk, mismatch.pk, missing.pk})

    def test_superuser_admin_cannot_edit_capture_or_attach_another_order(self):
        self.client.force_login(self.root)
        for model, obj in (("arriendo", self.rental), ("ordentrabajo", self.order)):
            url = reverse(f"appweb_admin:api_{model}_change", args=[obj.pk])
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.post(url, {"estado": "CERR"}).status_code, 403)
        url = reverse("appweb_admin:api_ordentrabajo_add")
        response = self.client.post(url, {"arriendo": self.rental.pk, "cliente": self.customer.pk,
                                          "tipo": "ALTA", "estado": "PEND"})
        self.assertIn("arriendo", response.context["adminform"].form.errors)
        self.assertEqual(OrdenTrabajo.objects.count(), 1)
        ArriendoItem.objects.create(arriendo=self.rental, maquinaria=self.extra)
        url = reverse("appweb_admin:api_maquinaria_change", args=[self.extra.pk])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_legacy_document_reads_and_query_counts_as_rows_grow(self):
        def add_legacy(number):
            machine = Maquinaria.objects.create(marca="Legacy032", serie=f"L-{number}")
            rental = Arriendo.objects.create(maquinaria=machine, cliente=self.customer, fecha_inicio="2026-01-01",
                                             tarifa="1.00", periodo="Dia", estado="Terminado")
            ArriendoItem.objects.create(arriendo=rental, maquinaria=machine)
            doc = Documento.objects.create(arriendo=rental, tipo="GD", numero=f"G-{number}",
                                           fecha_emision="2026-01-02", es_retiro=True)
            OrdenTrabajo.objects.create(arriendo=rental, cliente=self.customer, tipo="RETI", guia=doc)
            return doc

        def read(path):
            with CaptureQueriesContext(connection) as queries:
                response = self.api.get(path)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data, len(queries)

        doc = add_legacy(1)
        document, _ = read(f"/documentos/{doc.pk}")
        self.assertEqual(document["arriendo_id"], doc.arriendo_id)
        paths = ("/maquinarias?query=Legacy032", "/ordenes/estado-bodega?query=Legacy032")
        counts = [read(path)[1] for path in paths]
        add_legacy(2)
        for path, count in zip(paths, counts):
            rows, actual = read(path)
            self.assertEqual(len(rows), 2)
            self.assertEqual(actual, count)
