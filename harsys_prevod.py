#!/usr/bin/env python3
"""Převod exportu denní nabídky z Harsysu na menu.json pro TV (běží na ZBOXu).

Harsys posílá XML (windows-1250) přes FTP do ZBOXu. Tenhle skript vezme nejnovější
přijatý soubor, převede ho a sloučí s dosavadním menu.json:
  - dny z exportu nahradí stejné dny, ostatní zůstanou (dny starší 14 dní se zahodí),
  - jídlo, které obsluha během dne (od VYPRODANO_OD) smazala z dnešní nabídky, zůstane
    na TV přeškrtnuté s nápisem VYPRODÁNO; dřív ráno smazané jídlo prostě zmizí
    (bere se jako změna menu, ne jako vyprodané),
  - skupiny (Polévky / Hlavní jídla / Přílohy) a označení A, B1, C1 se dopočítají z cen.

Spouští ho systemd (při změně ve složce FTP a pro jistotu každých 30 s). Stejný soubor
zpracuje jen jednou. Proměnné prostředí TV_* slouží jen pro testování.
"""
import datetime
import glob
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET

FTP = os.environ.get("TV_FTP", "/srv/harsys-ftp")
DATA = os.environ.get("TV_DATA", "/var/lib/tv-menu")
MENU = os.path.join(DATA, "menu.json")
POSLEDNI = os.path.join(DATA, "posledni-export.sha256")
ARCHIV = os.path.join(DATA, "archiv")
ARCHIV_MAX = 200

PODNIK = "Jídelna Zikova"
DNI_ZPET = 14                      # starší dny se z menu.json zahodí
VYPRODANO_OD = datetime.time(10, 0)  # dřív smazané jídlo = změna menu, ne vyprodáno
PRAH_HLAVNI = 60                   # cena od 60 Kč = hlavní jídlo
# Cena hlavního jídla -> písmeno menu (bez přílohy A 100 / A+ 120 / B 90 / C 80,
# jídlo bez přílohy plná cena A 135 / A+ 155 / B 125 / C 115)
MENU_PODLE_CENY = {100: "A", 120: "A", 135: "A", 155: "A", 90: "B", 125: "B", 80: "C", 115: "C"}
# Polévka A 35 Kč, polévka B 26 Kč. Za 26 Kč nic jiného není, takže položka za 26 Kč je polévka,
# i když ji obsluha přidá na konec seznamu (polévka za 35 Kč se pozná jen podle pořadí).
POLEVKA_PODLE_CENY = {35: "A", 26: "B"}
CENA_JEN_POLEVKA = {26}
# Zkrácení názvů příloh na TV (ostatní názvy přesně podle Harsysu)
NAZVY_TV = {
    "Smažené hranolky": "Hranolky",
    "Vařené těstoviny": "Těstoviny",
    "Vařená Rýže": "Rýže",
    "Vařená rýže": "Rýže",
    "Zeleninový salát příloha": "Zeleninový salát",
}


def ted():
    t = os.environ.get("TV_TED")  # jen pro testy, např. 2026-11-24T12:00
    return datetime.datetime.fromisoformat(t) if t else datetime.datetime.now()


def log(*a):
    print(*a, flush=True)


def nejnovejsi_xml():
    soubory = [f for f in glob.glob(os.path.join(FTP, "**", "*"), recursive=True)
               if f.lower().endswith(".xml") and os.path.isfile(f)]
    return max(soubory, key=os.path.getmtime) if soubory else None


def cislo(text):
    c = float((text or "0").strip().replace(",", ".").replace(" ", ""))
    return int(c) if c == int(c) else c


def nacti_export(cesta):
    """Vrátí {datum: [položky bez označení]} v pořadí z Harsysu."""
    koren = ET.parse(cesta).getroot()
    dny = {}
    for dm in koren.iter("daily_menu"):
        d, m, r = (dm.findtext("date") or "").strip().split(".")
        datum = "%04d-%02d-%02d" % (int(r), int(m), int(d))
        polozky = []
        for meal in dm.iter("meal"):
            nazev = (meal.findtext("name") or "").strip().rstrip("/").strip()
            nazev = re.sub(r"\s*/[A-Z]$", "", nazev)  # přípony typu „/C“, „/H“ se nezobrazují
            if not nazev:
                continue
            nazev = NAZVY_TV.get(nazev, nazev)
            polozky.append({"nazev": nazev, "cena": cislo(meal.findtext("price"))})
        if polozky:
            dny[datum] = oznac_skupiny(polozky)
    return dny


def oznac_skupiny(polozky):
    """Polévky = levné položky před prvním hlavním jídlem, hlavní = od PRAH_HLAVNI (i když
    v Harsysu stojí až za přílohami), přílohy = zbytek."""
    prvni_hlavni = next((i for i, p in enumerate(polozky) if p["cena"] >= PRAH_HLAVNI), None)
    if prvni_hlavni is None:
        prvni_hlavni = min(2, len(polozky))
    vysledek = []
    for i, p in enumerate(polozky):
        if p["cena"] >= PRAH_HLAVNI:
            skupina = "Hlavní jídla"
        elif i < prvni_hlavni or p["cena"] in CENA_JEN_POLEVKA:
            skupina = "Polévky"
        else:
            skupina = "Přílohy"
        vysledek.append({"skupina": skupina, "nazev": p["nazev"], "cena": p["cena"]})
    return vysledek


def klic(p):
    # Jen podle názvu – jídlo, které se přesune do jiné skupiny, není vyprodané
    return p["nazev"]


def pridej_vyprodane(nove, stare):
    """Jídla ze starého dnešního menu, která v novém exportu chybí, vrátí jako vyprodaná
    (na původní místo za nejbližší předchozí jídlo, které zůstalo)."""
    vysledek = [dict(p) for p in nove]
    for p in vysledek:
        p.pop("vyprodano", None)
    klice = {klic(p) for p in vysledek}
    for i, stara in enumerate(stare):
        if klic(stara) in klice:
            continue
        kopie = {k: v for k, v in stara.items() if k != "cislo"}
        kopie["vyprodano"] = True
        pozice = None
        for predchozi in reversed(stare[:i]):
            j = next((n for n, p in enumerate(vysledek) if klic(p) == klic(predchozi)), None)
            if j is not None:
                pozice = j + 1
                break
        if pozice is None:
            pozice = next((n for n, p in enumerate(vysledek) if p["skupina"] == kopie["skupina"]), 0)
        vysledek.insert(pozice, kopie)
        klice.add(klic(kopie))
    return vysledek


def dopln_oznaceni(polozky):
    """Polévky podle ceny A (35) / B (26), víc stejných A1, A2…; hlavní jídla seřadit A → B → C
    a označit (jediné A jen „A“, jinak A1, A2…). Písmena se počítají i s vyprodanými jídly,
    takže se zbylým jídlům během dne nemění."""
    polevky = [p for p in polozky if p["skupina"] == "Polévky"]
    hlavni = [p for p in polozky if p["skupina"] == "Hlavní jídla"]
    prilohy = [p for p in polozky if p["skupina"] == "Přílohy"]

    def oznac(seznam, podle_ceny, jedine_bez_cisla):
        pismeno = lambda p: podle_ceny.get(p["cena"], "")
        seznam.sort(key=lambda p: pismeno(p) or "Z")
        for pism in sorted(set(podle_ceny.values())):
            skupina = [p for p in seznam if pismeno(p) == pism]
            for n, p in enumerate(skupina, 1):
                p["cislo"] = pism if (pism in jedine_bez_cisla and len(skupina) == 1) else pism + str(n)
        for p in seznam:
            if not pismeno(p):
                p.pop("cislo", None)

    oznac(polevky, POLEVKA_PODLE_CENY, "AB")
    oznac(hlavni, MENU_PODLE_CENY, "A")
    for p in prilohy:
        p.pop("cislo", None)
    poradi = ("skupina", "cislo", "nazev", "alergeny", "cena", "vyprodano")
    return [{k: p[k] for k in poradi if k in p} for p in polevky + hlavni + prilohy]


def zapis_menu(menu):
    radky = ["{",
             '  "podnik": %s,' % json.dumps(menu.get("podnik", PODNIK), ensure_ascii=False),
             '  "vygenerovano": %s,' % json.dumps(menu["vygenerovano"]),
             '  "dny": [']
    for i, den in enumerate(menu["dny"]):
        radky.append('    {"datum": "%s", "polozky": [' % den["datum"])
        radky.append(",\n".join("      " + json.dumps(p, ensure_ascii=False) for p in den["polozky"]))
        radky.append("    ]}" + ("," if i < len(menu["dny"]) - 1 else ""))
    radky += ["  ]", "}"]
    text = "\n".join(radky) + "\n"
    json.loads(text)
    fd, docasny = tempfile.mkstemp(dir=DATA, prefix=".menu-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.chmod(docasny, 0o644)
    os.replace(docasny, MENU)


def main():
    soubor = nejnovejsi_xml()
    if not soubor:
        return 0
    with open(soubor, "rb") as f:
        otisk = hashlib.sha256(f.read()).hexdigest()
    try:
        with open(POSLEDNI) as f:
            if f.read().strip() == otisk:
                return 0  # tenhle export už je zpracovaný
    except FileNotFoundError:
        pass

    try:
        export = nacti_export(soubor)
    except (ET.ParseError, ValueError) as e:
        # Nejspíš se soubor ještě nahrává – zkusí se znovu při dalším spuštění
        log("Export %s zatím nejde přečíst (%s) – zkusím znovu" % (soubor, e))
        return 0

    try:
        with open(MENU, encoding="utf-8") as f:
            menu = json.load(f)
    except (FileNotFoundError, ValueError):
        menu = {"podnik": PODNIK, "dny": []}

    nyni = ted()
    dnes = nyni.date().isoformat()
    stare_dny = {d["datum"]: d["polozky"] for d in menu.get("dny", [])}
    hranice = (nyni.date() - datetime.timedelta(days=DNI_ZPET)).isoformat()

    for datum, polozky in export.items():
        if datum == dnes and datum in stare_dny and nyni.time() >= VYPRODANO_OD:
            polozky = pridej_vyprodane(polozky, stare_dny[datum])
        stare_dny[datum] = dopln_oznaceni(polozky)

    menu["podnik"] = menu.get("podnik") or PODNIK
    menu["vygenerovano"] = nyni.isoformat(timespec="seconds")
    menu["dny"] = [{"datum": d, "polozky": stare_dny[d]} for d in sorted(stare_dny) if d >= hranice]
    zapis_menu(menu)

    os.makedirs(ARCHIV, exist_ok=True)
    shutil.copy2(soubor, os.path.join(ARCHIV, nyni.strftime("%Y%m%d-%H%M%S") + ".xml"))
    for stary in sorted(glob.glob(os.path.join(ARCHIV, "*.xml")))[:-ARCHIV_MAX]:
        os.remove(stary)
    with open(POSLEDNI, "w") as f:
        f.write(otisk + "\n")

    vyprodano = [p["nazev"] for d in export if d == dnes for p in stare_dny[d] if p.get("vyprodano")]
    log("Zpracován export %s: dny %s%s" % (os.path.basename(soubor), ", ".join(sorted(export)),
        ("; vyprodáno: " + ", ".join(vyprodano)) if vyprodano else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
