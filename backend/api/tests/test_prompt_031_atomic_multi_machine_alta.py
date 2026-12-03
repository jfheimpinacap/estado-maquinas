from copy import deepcopy
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from rest_framework.exceptions import ValidationError

from api.models import Arriendo, ArriendoItem, Cliente, Documento, Maquinaria, Obra, OrdenTrabajo
from api.services.multi_machine_alta import create_multi_machine_alta, validate_multi_machine_alta_payload


class AtomicMultiMachineAltaTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = Cliente.objects.create(razon_social="P031", rut="31-0")
        cls.work = Obra.objects.create(nombre="Obra P031", direccion="Calle 31")
        cls.first = Maquinaria.objects.create(marca="Primera", serie="ORIGINAL")
        cls.second = Maquinaria.objects.create(marca="Segunda", serie=None)
        cls.third = Maquinaria.objects.create(marca="Tercera", serie="TERCERA")
        rental = Arriendo.objects.create(
            cliente=cls.customer, obra=cls.work, maquinaria=cls.first,
            fecha_inicio="2026-01-01", periodo="Dia", tarifa="1.00",
        )
        ArriendoItem.objects.create(arriendo=rental, maquinaria=cls.first)
        OrdenTrabajo.objects.create(arriendo=rental, cliente=cls.customer, tipo="ALTA")
        Documento.objects.create(arriendo=rental, tipo="GD", numero="P031", fecha_emision="2026-01-01")

    def payload(self, *machines):
        return {
            "cliente_id": self.customer.pk, "obra_id": self.work.pk,
            "condiciones_comunes": {
                "fecha_inicio": "2026-10-01", "fecha_termino": "2026-10-18",
                "periodo": "Semana", "tarifa": "1234.56",
            },
            "lineas": [{"maquinaria_id": machine.pk} for machine in machines],
        }

    def snapshot(self):
        return {
            model: list(model.objects.order_by("pk").values())
            for model in (Cliente, Obra, Maquinaria, Arriendo, ArriendoItem, OrdenTrabajo, Documento)
        }

    def assert_creation(self, machines):
        payload = self.payload(*machines)
        original = deepcopy(payload)
        before = self.snapshot()
        result = create_multi_machine_alta(payload)
        self.assertEqual(payload, original)
        rental = Arriendo.objects.get(pk=result.arriendo.pk)
        order = OrdenTrabajo.objects.get(pk=result.orden_trabajo.pk)
        items = tuple(rental.items.order_by("maquinaria_id"))
        self.assertEqual(result.items, items)
        expected_ids = sorted(machine.pk for machine in machines)
        self.assertEqual([item.maquinaria_id for item in items], expected_ids)
        self.assertEqual((rental.maquinaria_id, order.maquinaria_id), (expected_ids[0], expected_ids[0]))
        self.assertEqual((rental.cliente, rental.obra, order.cliente, order.arriendo),
                         (self.customer, self.work, self.customer, rental))
        self.assertEqual((rental.fecha_inicio, rental.fecha_termino, rental.periodo, rental.tarifa, rental.estado),
                         (date(2026, 10, 1), date(2026, 10, 18), "Semana", Decimal("1234.56"), "Activo"))
        self.assertEqual((order.tipo, order.estado, order.tipo_comercial, order.es_facturable),
                         ("ALTA", "PEND", "A", False))
        self.assertEqual((order.guia_id, order.factura_id, order.monto_neto, order.monto_iva, order.monto_total),
                         (None, None, None, None, None))
        self.assertEqual(order.detalle_lineas, [
            {"maquinaria_id": item.maquinaria_id, "arriendo_item_id": item.pk, "serie": item.maquinaria.serie}
            for item in items
        ])
        added = {Arriendo: {rental.pk}, OrdenTrabajo: {order.pk}, ArriendoItem: {item.pk for item in items}}
        for model, rows in self.snapshot().items():
            new_ids = added.get(model, set())
            self.assertEqual(len(rows), len(before[model]) + len(new_ids))
            self.assertEqual([row for row in rows if row["id"] not in new_ids], before[model])

    def test_single_machine(self):
        self.assert_creation([self.second])

    def test_reverse_selection_captures_current_series_and_null(self):
        Maquinaria.objects.filter(pk=self.first.pk).update(serie="ACTUAL")
        self.assert_creation([self.third, self.second, self.first])

    def test_invalid_payloads_leave_database_intact(self):
        before = self.snapshot()
        for payload in (self.payload(self.first, self.first),
                        validate_multi_machine_alta_payload(self.payload(self.first))):
            with self.subTest(payload_type=type(payload)), self.assertRaises(ValidationError):
                create_multi_machine_alta(payload)
            self.assertEqual(self.snapshot(), before)

    def test_external_validation_becomes_stale(self):
        payload = self.payload(self.first, self.third)
        validate_multi_machine_alta_payload(payload)
        self.third.delete()
        before = self.snapshot()
        with self.assertRaises(ValidationError) as error:
            create_multi_machine_alta(payload)
        self.assertIn("maquinaria_id", error.exception.detail["lineas"]["1"])
        self.assertEqual(self.snapshot(), before)

    def assert_failure_rolls_back(self, manager, fail):
        before = self.snapshot()
        with patch.object(manager, "create", side_effect=fail):
            with self.assertRaisesMessage(DatabaseError, "fallo P031"):
                create_multi_machine_alta(self.payload(self.third, self.second, self.first))
        self.assertEqual(self.snapshot(), before)

    def test_header_failure(self):
        self.assert_failure_rolls_back(Arriendo.objects, DatabaseError("fallo P031"))

    def test_intermediate_item_failure(self):
        create_item = ArriendoItem.objects.create

        def fail_on_second(arriendo, maquinaria):
            if maquinaria.pk == self.second.pk:
                self.assertEqual(list(arriendo.items.values_list("maquinaria_id", flat=True)), [self.first.pk])
                raise DatabaseError("fallo P031")
            return create_item(arriendo=arriendo, maquinaria=maquinaria)

        self.assert_failure_rolls_back(ArriendoItem.objects, fail_on_second)

    def test_order_failure_after_all_items(self):
        def fail_order(arriendo, **kwargs):
            self.assertEqual(arriendo.items.count(), 3)
            raise DatabaseError("fallo P031")

        self.assert_failure_rolls_back(OrdenTrabajo.objects, fail_order)
