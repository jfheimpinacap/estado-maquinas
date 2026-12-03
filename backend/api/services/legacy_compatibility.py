"""Compatibility of singular operations with persisted rental participations."""

from django.db.models import Q

from api.models import Arriendo, ArriendoItem, OrdenTrabajo


MESSAGE = "Operación singular incompatible con las participaciones de este arriendo."


def incompatible_rental_ids(rentals):
    """Count physical rows and verify snapshot references against the same rental."""
    rows = ArriendoItem.objects.filter(arriendo__in=rentals).values_list(
        "arriendo_id", "pk", "maquinaria_id", "arriendo__maquinaria_id"
    )
    singles = {}
    blocked = set()
    for rental_id, item_id, machine_id, legacy_id in rows.iterator():
        if machine_id != legacy_id or rental_id in singles:
            blocked.add(rental_id)
        singles[rental_id] = (item_id, machine_id)

    candidates = singles.keys() - blocked
    orders = OrdenTrabajo.objects.filter(arriendo_id__in=candidates).values_list(
        "arriendo_id", "detalle_lineas"
    )
    for rental_id, lines in orders.iterator():
        if not isinstance(lines, list):
            continue
        for line in lines:
            if not isinstance(line, dict):
                continue
            pair = (line.get("arriendo_item_id"), line.get("maquinaria_id"))
            if all(type(pk) is int for pk in pair) and pair == singles[rental_id]:
                blocked.add(rental_id)
                break
    return blocked


def rental_is_incompatible(pk):
    return pk is not None and bool(incompatible_rental_ids(Arriendo.objects.filter(pk=pk)))


def rentals_for_machines(machines):
    ids = machines.values("pk")
    return Arriendo.objects.filter(Q(maquinaria_id__in=ids) | Q(items__maquinaria_id__in=ids))
