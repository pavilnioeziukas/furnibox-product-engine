"""Excel equivalents of the panel, shelf and cabinet-part calculators."""
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
import re

PANEL_STEPS = {
    "Medžiaga": (0, "C"),
    "Bazinis darbas": (1, "D"),
    "Fiksuota dalis": (2, "E"),
    "Pakuotė W": (4, "F"),
    "Papildomas darbas X": (5, "G"),
    "Kainos korekcija": (6, "H"),
}


def add_calculators(book, original, settings, panel_source, shelf_source, cabinet_rows, cabinet_config, engine,
                    comparable, source_sheet, put, formulas):
    rates = source_sheet(book, "Detalių koeficientai", ["Šaltinis", "Parametras", "Vertė"])
    rates.column_dimensions["A"].width = 38
    rates.column_dimensions["B"].width = 40
    ref = {}
    def rate(group, label, value):
        rates.append([group, label, value])
        ref[group, label] = f"'Detalių koeficientai'!$C${rates.max_row}"
    for group in ("panel", "shelf"):
        for code, value in settings[group].items():
            rate(group, code, value)
    rate("panel", "price_correction", settings["panel"].get("price_correction", engine.defaults("panel")["price_correction"])) if ("panel","price_correction") not in ref else None
    for code, value in {"small_limit": .1, "medium_limit": .2, "small": 3, "medium": 1.5, "large": 1}.items():
        rate("shelf", code, value)
    for code, value in cabinet_config.items():
        rate("cabinet", code, value)
    rate("Bendra", "Galutinis skaičiuoklės antkainis %", settings.get("markup_percent", 0))
    rate("Bendra", "mm² viename m²", 1_000_000)
    area_factor = ref["Bendra", "mm² viename m²"]
    panels = source_sheet(book, "Panelių skaičiavimas", ["SKU", "Detalė", "Ilgis mm", "Plotis mm", "Spalva", "Plotas m²", "Šaltinis"])
    shelf = source_sheet(book, "Lentynų skaičiavimas", ["SKU", "Šeima", "Ilgis mm", "Plotis mm", "Pakuotė R", "Kartonas S",
                        "Šaltinio daugiklis", "Plotas m²", "Ploto koeficientas", "Medinė dalis U", "U + R + S", "Šaltinis"])
    cabinet = source_sheet(book, "Spintelių detalių skaičiavimas", ["SKU", "Tipas", "Spalva", "Ilgis mm", "Plotis mm",
                          "Plotas m²", "Mažos detalės priedas", "Furnix savikaina", "Furnibox pirkimo kaina", "Šaltinis"])
    known_panels = {r["sku"].casefold(): r for r in panel_source["rows"]}
    known_shelves = defaultdict(list)
    families = defaultdict(set)
    for r in shelf_source["rows"]:
        if r["packaging"] is None or r["cardboard"] is None or any("tip" in s.casefold() for s in r["issues"]):
            continue
        for sku in (r["sku"],r["pack"]):
            if sku:
                known_shelves[sku.casefold()].append(r)
        families[r["sku"][:2].upper(), r["kind"]].add((r["packaging"],r["cardboard"]))
    cabinets = {str(r[0]).casefold():r for r in cabinet_rows if r[0]}
    panel_indices, shelf_indices, cabinet_indices = {}, {}, {}
    found=Counter()
    gaps=Counter()

    for n,r in enumerate(original["BOM COMPONENT COSTS"].iter_rows(min_row=2,values_only=True),2):
        top, _, _, sku, _, _, raw_price, _, _, source, *_ = r
        issuer = str(source or "")
        if not (issuer.startswith("CALCULATOR:") or issuer in ("CABINET PART CALCULATION","Historical shelf quote: U + R + S")):
            continue
        label = str(sku).partition(" · ")[2]
        sku = str(sku).partition(" · ")[0]
        if "Panelių skaičiuoklė" in issuer:
            row = known_panels.get(str(top).casefold())
            if not row or label not in PANEL_STEPS:
                gaps[issuer]+=1
                continue
            index,_ = PANEL_STEPS[label]
            result = engine.calculate("panel", row, settings["panel"])
            area = result["area"]
            field = {"Medžiaga":row["color"],"Bazinis darbas":"work","Fiksuota dalis":"fixed",
                     "Pakuotė W":"packaging","Papildomas darbas X":"extra_work","Kainos korekcija":"price_correction"}[label]
            factor = 1 if field in ("fixed","price_correction") else area
            amount = result["parts"][index][1]
            if not comparable(raw_price,amount/factor):
                gaps[issuer]+=1
                continue
            if top not in panel_indices:
                panels.append([top,row["detail"],row["length"],row["width"],row["color"],area,panel_source["source"]])
                i=panel_indices[top]=len(panel_indices)+2
                put(formulas,panels.title,f"F{i}",f"C{i}*D{i}/{area_factor}",area)
            i=panel_indices[top]
            put(formulas,"BOM COMPONENT COSTS",f"G{n}",ref["panel",field],raw_price)
            if factor!=1 or field not in ("fixed","price_correction"):
                put(formulas,"BOM COMPONENT COSTS",f"E{n}",f"'{panels.title}'!F{i}",area)
            found["Panelės"]+=1
        elif issuer=="CABINET PART CALCULATION":
            row=cabinets.get(sku.casefold())
            if not row:
                gaps[issuer]+=1
                continue
            kind,color,length,width=row[13:17]
            area=length*width/1_000_000
            material = cabinet_config.get(f"{color} material rate",0)
            tariff=cabinet_config["BACK rate"] if kind=="BACK" else cabinet_config["Processing rate"]+material
            surcharge=cabinet_config["Small part surcharge"] if area<cabinet_config["Small part threshold"] else 0
            cost=area*tariff+surcharge
            transfer=cost*(1+cabinet_config["Furnix markup"]/100)
            result=float(Decimal(str(transfer)).quantize(Decimal(10)**-int(cabinet_config["Output decimals"]),rounding=ROUND_HALF_UP))
            if not comparable(result,raw_price):
                gaps[issuer]+=1
                continue
            if sku not in cabinet_indices:
                cabinet.append([sku,kind,color,length,width,area,surcharge,cost,result,"Cabinet Parts Pricing · CABINET PART PRICES"])
                i=cabinet_indices[sku]=len(cabinet_indices)+2
                back=ref["cabinet","BACK rate"];work=ref["cabinet","Processing rate"]
                threshold=ref["cabinet","Small part threshold"]; extra=ref["cabinet","Small part surcharge"]
                markup=ref["cabinet","Furnix markup"]; digits=ref["cabinet","Output decimals"]
                mat=ref.get(("cabinet",f"{color} material rate"),"0")
                for address,expr,value in (
                    ("F",f"D{i}*E{i}/{area_factor}",area),
                    ("G",f"IF(F{i}<{threshold},{extra},0)",surcharge),
                    ("H",f'F{i}*IF(B{i}="BACK",{back},{work}+{mat})+G{i}',cost),
                    ("I",f"ROUND(H{i}*(1+{markup}/100),{digits})",result)):
                    put(formulas,cabinet.title,f"{address}{i}",expr,value)
            put(formulas,"BOM COMPONENT COSTS",f"G{n}",f"'{cabinet.title}'!I{cabinet_indices[sku]}",raw_price)
            found["Spintelių detalės"]+=1
        else:
            candidates=known_shelves.get(sku.casefold(),[])
            if not candidates:
                m=re.fullmatch(r'(EU|US)-SREW-SHELF-(?:(FIXVEN|FIX|OVEN|CORNER)(?:-[A-Z_]+)?-)?(\d+(?:[.,]\d+)?)\s*X\s*(\d+(?:[.,]\d+)?)-(WW|BB|NO)(-PP)?',sku.upper())
                if m:
                    market, family, length, width,_,_=m.groups()
                    family="SREW-SHELF-"+(family or "PAPR")
                    if len(families[market,family])==1:
                        R,S=next(iter(families[market,family]))
                        candidates=[dict(kind=family,length=float(length.replace(",",".")),width=float(width.replace(",",".")),packaging=R,cardboard=S,source_multiplier=1,source_row="SKU matmenys ir šeimos R/S")]
            options={}
            for row in candidates:
                out=engine.calculate("shelf",row,settings["shelf"])
                parts=[v for _,v in out["parts"]]
                if not parts:
                    continue
                _, coeff, multiplier, U, R, S=parts
                column, value = ("E",R) if label=="Pakuotė R" else ("F",S) if label=="Kartonas S" else (
                    ("K",out["total"]) if not label and issuer=="Historical shelf quote: U + R + S" else ("J",U))
                sig=(sku,row["kind"],row["length"],row["width"],R,S,multiplier)
                if comparable(raw_price,value):
                    options[sig]=(row,out["area"],coeff,U,column)
            if len(options)!=1:
                gaps[issuer]+=1
                continue
            sig,(row,area,coeff,U,column)=next(iter(options.items()))
            _,family,_,_,R,S,multiplier=sig
            if sig not in shelf_indices:
                shelf.append([*sig,area,coeff,U,U+R+S,f'{shelf_source["source"]} · {row.get("source_row","")}'])
                i=shelf_indices[sig]=len(shelf_indices)+2
                small=ref["shelf","small"]; medium=ref["shelf","medium"]; large=ref["shelf","large"]
                small_limit=ref["shelf","small_limit"]; medium_limit=ref["shelf","medium_limit"]; tariff=ref["shelf",family]
                for address,expr,value in (
                    ("H",f"C{i}*D{i}/{area_factor}",area),
                    ("I",f"IF(H{i}<{small_limit},{small},IF(H{i}<{medium_limit},{medium},{large}))",coeff),
                    ("J",f"(H{i}*{tariff}-E{i}-F{i})*I{i}*G{i}",U),
                    ("K",f"SUM(J{i},E{i},F{i})",U+R+S)):
                    put(formulas,shelf.title,f"{address}{i}",expr,value)
            put(formulas,"BOM COMPONENT COSTS",f"G{n}",f"'{shelf.title}'!{column}{shelf_indices[sig]}",raw_price)
            found["Lentynos"]+=1
    for n,r in enumerate(original["SO LINE PRICES"].iter_rows(min_row=2,values_only=True),2):
        if comparable(r[18],settings.get("markup_percent",0)) and r[20]:
            put(formulas,"SO LINE PRICES",f"S{n}",ref["Bendra","Galutinis skaičiuoklės antkainis %"],r[18])
    return found,gaps

