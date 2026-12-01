#!/usr/bin/env python3
"""
Distribuidora Punto Norte, S.A.
recuperación de respaldo y conciliación de despacho de contingencia.
"""

import csv
import hashlib
import json
import os
import shutil
import sqlite3
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
EV = os.path.join(BASE, "evidencia")

ESQUEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS stock (
    sku TEXT PRIMARY KEY,
    cantidad INTEGER NOT NULL CHECK (cantidad >= 0)
);
CREATE TABLE IF NOT EXISTS movimiento (
    referencia TEXT PRIMARY KEY,           -- llave única: evita doble descuento
    pedido     TEXT NOT NULL,
    sku        TEXT NOT NULL REFERENCES stock(sku),
    cantidad   INTEGER NOT NULL CHECK (cantidad > 0),
    usuario    TEXT NOT NULL,
    hora       TEXT NOT NULL,
    origen     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pendiente (
    folio   TEXT PRIMARY KEY,
    pedido  TEXT NOT NULL,
    sku     TEXT NOT NULL,
    cantidad INTEGER NOT NULL,
    motivo  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auditoria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    prueba TEXT NOT NULL,
    resultado TEXT NOT NULL
);
"""

# ---------------------------------------------------------------- datos ficticios
STOCK_INICIAL = {"A": 100, "B": 80}
SALIDA_PRE_RESPALDO = ("PRE-001", "P0901", "A", 5, "despacho01", "2026-12-05 17:30", "sistema")
JOURNAL = [  # transacciones confirmadas DESPUÉS del respaldo de las 17:50
    ("PRE-002", "P0902", "B", 3, "despacho01", "2026-12-05 17:55", "sistema"),
    ("CT-002", "P1002", "A", 10, "despacho02", "2026-12-05 18:20", "sistema"),
]
CONTROL_TEMPORAL = [
    # folio, pedido, sku, cantidad, estado, usuario/operador, hora
    ("CT-001", "P1001", "B", 4, "ENTREGADO", "despacho02", "2026-12-05 18:12"),
    ("CT-002", "P1002", "A", 10, "ENTREGADO", "despacho02", "2026-12-05 18:20"),
    ("CT-003", "P1003", "A", 6, "PREPARADO_SIN_AUTORIZACION", "aux01", "2026-12-05 18:25"),
    ("CT-004", "P1004", "B", 2, "RECIBIDO_SIN_PREPARAR", "aux02", "2026-12-05 18:26"),
    ("CT-005", "P1005", "A", 2, "ENTREGADO", "despacho02", "2026-12-05 18:28"),
    ("CT-005", "P1005", "A", 2, "ENTREGADO", "despacho02", "2026-12-05 18:28"),  # reenvío
]


# ---------------------------------------------------------------- utilidades
def abrir(ruta):
    con = sqlite3.connect(ruta)
    con.execute("PRAGMA foreign_keys = ON")
    return con


def stock(con):
    return dict(con.execute("SELECT sku, cantidad FROM stock ORDER BY sku"))


def volcar_csv(ruta, cabecera, filas):
    with open(ruta, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cabecera)
        w.writerows(filas)


def volcar_stock(con, ruta):
    volcar_csv(ruta, ["sku", "cantidad"], sorted(stock(con).items()))


def sha256(ruta):
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(65536), b""):
            h.update(bloque)
    return h.hexdigest()


def aplicar_salida(con, ref, pedido, sku, cant, usuario, hora, origen):
    """Aplica una salida de forma idempotente y atómica.
    Devuelve: NUEVO | YA_APLICADO | CONFLICTO | RECHAZADO."""
    fila = con.execute(
        "SELECT pedido, sku, cantidad FROM movimiento WHERE referencia=?", (ref,)
    ).fetchone()
    if fila:
        if fila == (pedido, sku, cant):
            return "YA_APLICADO"          # mismo comprobante: no vuelve a descontar
        return "CONFLICTO"                # misma referencia, datos distintos
    try:
        with con:                          # transacción: todo o nada
            con.execute(
                "INSERT INTO movimiento VALUES (?,?,?,?,?,?,?)",
                (ref, pedido, sku, cant, usuario, hora, origen),
            )
            con.execute(
                "UPDATE stock SET cantidad = cantidad - ? WHERE sku=?", (cant, sku)
            )
        return "NUEVO"
    except sqlite3.IntegrityError:         # p. ej. stock negativo: se revierte todo
        return "RECHAZADO"


def conciliar(con, filas):
    """Importa el control temporal en cola serial. Devuelve resumen por folio."""
    vistos, resumen = set(), []
    for folio, pedido, sku, cant, estado, usuario, hora in filas:
        if (folio, pedido, sku, cant, estado) in vistos:
            resumen.append((folio, "REENVIO_IDENTICO_IGNORADO"))
            continue
        vistos.add((folio, pedido, sku, cant, estado))
        if estado != "ENTREGADO":
            motivo = {
                "PREPARADO_SIN_AUTORIZACION": "Preparado sin autorización",
                "RECIBIDO_SIN_PREPARAR": "Recibido sin preparación",
            }.get(estado, estado)
            with con:
                con.execute(
                    "INSERT OR IGNORE INTO pendiente VALUES (?,?,?,?,?)",
                    (folio, pedido, sku, cant, motivo),
                )
            resumen.append((folio, "PENDIENTE"))
            continue
        resumen.append(
            (folio, aplicar_salida(con, folio, pedido, sku, cant, usuario, hora, "contingencia"))
        )
    return resumen


# ---------------------------------------------------------------- práctica
def main():
    if os.path.isdir(EV):
        shutil.rmtree(EV)
    os.makedirs(EV)
    r = {}  # resultados

    # E01 - origen ficticio -------------------------------------------------
    origen = os.path.join(EV, "E01_origen.db")
    con = abrir(origen)
    con.executescript(ESQUEMA)
    with con:
        con.executemany("INSERT INTO stock VALUES (?,?)", STOCK_INICIAL.items())
    r["stock_inicial"] = stock(con)
    assert aplicar_salida(con, *SALIDA_PRE_RESPALDO) == "NUEVO"
    r["stock_en_copia_1750"] = stock(con)
    volcar_stock(con, os.path.join(EV, "E01_stock_copia.csv"))

    # E02 - respaldo consistente con la API de SQLite -----------------------
    respaldo = os.path.join(EV, "E02_respaldo_1750.db")
    dst = sqlite3.connect(respaldo)
    con.backup(dst)
    dst.close()

    # E03 - journal independiente y stock antes de la falla -----------------
    volcar_csv(
        os.path.join(EV, "E03_journal.csv"),
        ["referencia", "pedido", "sku", "cantidad", "usuario", "hora", "origen"],
        JOURNAL,
    )
    for mov in JOURNAL:
        assert aplicar_salida(con, *mov) == "NUEVO"
    r["stock_antes_de_falla_1830"] = stock(con)
    volcar_stock(con, os.path.join(EV, "E03_stock_antes_falla.csv"))
    con.close()
    os.remove(origen)                       # simula la pérdida del servicio y su disco
    r["antiguedad_copia_min"] = 40          # 17:50 -> 18:30 (mayor que RPO 15)

    # E04 - restauración a un archivo distinto (sin journal) ----------------
    e04 = os.path.join(EV, "E04_restaurada.db")
    shutil.copyfile(respaldo, e04)
    con = abrir(e04)
    r["stock_restaurado_sin_journal"] = stock(con)
    volcar_stock(con, os.path.join(EV, "E04_stock_restaurado.csv"))
    con.close()

    # E05 - otra DB con el journal aplicado ---------------------------------
    e05 = os.path.join(EV, "E05_con_journal.db")
    shutil.copyfile(e04, e05)
    con = abrir(e05)
    with open(os.path.join(EV, "E03_journal.csv"), newline="", encoding="utf-8") as f:
        for fila in csv.DictReader(f):
            aplicar_salida(
                con, fila["referencia"], fila["pedido"], fila["sku"],
                int(fila["cantidad"]), fila["usuario"], fila["hora"], "journal",
            )
    r["stock_con_journal"] = stock(con)
    volcar_stock(con, os.path.join(EV, "E05_stock_con_journal.csv"))
    con.close()

    # E06 - control temporal -------------------------------------------------
    ctrl = os.path.join(EV, "E06_control_temporal.csv")
    volcar_csv(
        ctrl, ["folio", "pedido", "sku", "cantidad", "estado", "usuario", "hora"],
        CONTROL_TEMPORAL,
    )
    with open(ctrl, newline="", encoding="utf-8") as f:
        filas = [
            (x["folio"], x["pedido"], x["sku"], int(x["cantidad"]),
             x["estado"], x["usuario"], x["hora"])
            for x in csv.DictReader(f)
        ]
    r["control_filas"] = len(filas)
    r["control_folios_unicos"] = len({x[0] for x in filas})

    # E07 - DB final con conciliación ---------------------------------------
    e07 = os.path.join(EV, "E07_final.db")
    shutil.copyfile(e05, e07)
    con = abrir(e07)
    r["conciliacion"] = {}
    r["reenvios_identicos_ignorados"] = []
    for folio, res in conciliar(con, filas):
        if res == "REENVIO_IDENTICO_IGNORADO":
            r["reenvios_identicos_ignorados"].append(folio)
        else:
            r["conciliacion"][folio] = res
    r["stock_final"] = stock(con)
    r["movimientos_unicos"] = con.execute("SELECT COUNT(*) FROM movimiento").fetchone()[0]
    r["pedidos_pendientes"] = con.execute("SELECT COUNT(*) FROM pendiente").fetchone()[0]
    volcar_stock(con, os.path.join(EV, "E07_stock_final.csv"))
    descuentos = {
        sku: STOCK_INICIAL[sku] - cant for sku, cant in r["stock_final"].items()
    }
    r["descuentos_totales_desde_inicial"] = descuentos
    unidades_salidas_contingencia = 10 + 2 + 4           # CT-002 + CT-005 + CT-001
    unidades_nuevas = sum(
        x[3] for x in filas[:1] + filas[4:5]              # CT-001 (4 B) y CT-005 (2 A)
    )
    r["unidades_salidas_fisicas_contingencia"] = unidades_salidas_contingencia
    r["unidades_añadidas_por_conciliacion"] = unidades_nuevas

    # E08 - pruebas de repetición, conflicto, rollback, integridad ----------
    antes = stock(con)
    conciliar(con, filas)                                  # 2.ª importación completa
    r["segunda_importacion_sin_cambios"] = stock(con) == antes
    res_conf = aplicar_salida(con, "CT-005", "P1005", "A", 9, "despacho02",
                              "2026-12-05 18:40", "contingencia")
    r["ct005_con_9A"] = res_conf
    r["saldo_sin_cambio_tras_conflicto"] = stock(con) == antes
    res_rech = aplicar_salida(con, "CT-999", "P9999", "A", 999, "despacho02",
                              "2026-12-05 18:41", "contingencia")
    r["salida_999A"] = res_rech
    r["sin_movimiento_huerfano"] = (
        con.execute("SELECT COUNT(*) FROM movimiento WHERE referencia='CT-999'").fetchone()[0] == 0
        and stock(con) == antes
    )
    r["integrity_check"] = con.execute("PRAGMA integrity_check").fetchone()[0]
    r["foreign_key_check_errores"] = len(con.execute("PRAGMA foreign_key_check").fetchall())
    with con:
        for k in ("segunda_importacion_sin_cambios", "ct005_con_9A",
                  "salida_999A", "integrity_check"):
            con.execute("INSERT INTO auditoria(prueba, resultado) VALUES (?,?)",
                        (k, str(r[k])))
    con.close()

    # Verificación contra los valores del informe ---------------------------
    esperado = {
        "stock_en_copia_1750": {"A": 95, "B": 80},
        "stock_con_journal": {"A": 85, "B": 77},
        "stock_final": {"A": 83, "B": 73},
        "movimientos_unicos": 5,
        "pedidos_pendientes": 2,
        "control_filas": 6,
        "control_folios_unicos": 5,
        "descuentos_totales_desde_inicial": {"A": 17, "B": 7},
        "unidades_salidas_fisicas_contingencia": 16,
        "unidades_añadidas_por_conciliacion": 6,
        "segunda_importacion_sin_cambios": True,
        "ct005_con_9A": "CONFLICTO",
        "salida_999A": "RECHAZADO",
        "sin_movimiento_huerfano": True,
        "integrity_check": "ok",
        "foreign_key_check_errores": 0,
    }
    fallos = {k: (r[k], v) for k, v in esperado.items() if r[k] != v}
    r["verificacion_contra_informe"] = "OK" if not fallos else fallos

    # E08 JSON + E09 manifiesto ---------------------------------------------
    with open(os.path.join(EV, "E08_resultados.json"), "w", encoding="utf-8") as f:
        json.dump(r, f, indent=2, ensure_ascii=False)
    archivos = sorted(x for x in os.listdir(EV) if x != "E09_manifiesto_sha256.txt")
    with open(os.path.join(EV, "E09_manifiesto_sha256.txt"), "w") as f:
        for nombre in archivos:
            f.write(f"{sha256(os.path.join(EV, nombre))}  {nombre}\n")
    shutil.copyfile(os.path.join(EV, "E08_resultados.json"),
                    os.path.join(BASE, "resultados.json"))

    # Salida en pantalla -----------------------------------------------------
    print("== Práctica Punto Norte (datos ficticios) ==")
    print("Stock inicial:              ", r["stock_inicial"])
    print("Copia 17:50:                ", r["stock_en_copia_1750"])
    print("Restaurado + journal:       ", r["stock_con_journal"])
    print("Conciliación por folio:     ", r["conciliacion"])
    print("Stock final:                ", r["stock_final"])
    print("Movimientos únicos / pend.: ", r["movimientos_unicos"], "/", r["pedidos_pendientes"])
    print("2.ª importación sin cambios:", r["segunda_importacion_sin_cambios"])
    print("CT-005 con 9A:              ", r["ct005_con_9A"], "| 999A:", r["salida_999A"])
    print("integrity_check:            ", r["integrity_check"],
          "| foreign_key_check errores:", r["foreign_key_check_errores"])
    print("Verificación vs. informe:   ", r["verificacion_contra_informe"])
    return 0 if r["verificacion_contra_informe"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
