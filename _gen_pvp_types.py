"""Generate pvp_types.py from lgreski Pokemon.csv + gen09.csv matched to our POKEMON list."""
from __future__ import annotations

import csv
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAIN = ROOT / "main.py"
OUT = ROOT / "pvp_types.py"

# Official type chart: attacker -> defender -> multiplier
TYPES = (
    "Normal", "Fire", "Water", "Electric", "Grass", "Ice",
    "Fighting", "Poison", "Ground", "Flying", "Psychic", "Bug",
    "Rock", "Ghost", "Dragon", "Dark", "Steel", "Fairy",
)

# Rows = attacking type, cols = defending type (same order as TYPES)
# Values: 0, 0.5, 1, 2
CHART = {
    "Normal":   {"Rock": 0.5, "Ghost": 0, "Steel": 0.5},
    "Fire":     {"Fire": 0.5, "Water": 0.5, "Grass": 2, "Ice": 2, "Bug": 2, "Rock": 0.5, "Dragon": 0.5, "Steel": 2},
    "Water":    {"Fire": 2, "Water": 0.5, "Grass": 0.5, "Ground": 2, "Rock": 2, "Dragon": 0.5},
    "Electric": {"Water": 2, "Electric": 0.5, "Grass": 0.5, "Ground": 0, "Flying": 2, "Dragon": 0.5},
    "Grass":    {"Fire": 0.5, "Water": 2, "Grass": 0.5, "Poison": 0.5, "Ground": 2, "Flying": 0.5, "Bug": 0.5, "Rock": 2, "Dragon": 0.5, "Steel": 0.5},
    "Ice":      {"Fire": 0.5, "Water": 0.5, "Grass": 2, "Ice": 0.5, "Ground": 2, "Flying": 2, "Dragon": 2, "Steel": 0.5},
    "Fighting": {"Normal": 2, "Ice": 2, "Poison": 0.5, "Flying": 0.5, "Psychic": 0.5, "Bug": 0.5, "Rock": 2, "Ghost": 0, "Dark": 2, "Steel": 2, "Fairy": 0.5},
    "Poison":   {"Grass": 2, "Poison": 0.5, "Ground": 0.5, "Rock": 0.5, "Ghost": 0.5, "Steel": 0, "Fairy": 2},
    "Ground":   {"Fire": 2, "Electric": 2, "Grass": 0.5, "Poison": 2, "Flying": 0, "Bug": 0.5, "Rock": 2, "Steel": 2},
    "Flying":   {"Electric": 0.5, "Grass": 2, "Fighting": 2, "Bug": 2, "Rock": 0.5, "Steel": 0.5},
    "Psychic":  {"Fighting": 2, "Poison": 2, "Psychic": 0.5, "Dark": 0, "Steel": 0.5},
    "Bug":      {"Fire": 0.5, "Grass": 2, "Fighting": 0.5, "Poison": 0.5, "Flying": 0.5, "Psychic": 2, "Ghost": 0.5, "Dark": 2, "Steel": 0.5, "Fairy": 0.5},
    "Rock":     {"Fire": 2, "Ice": 2, "Fighting": 0.5, "Ground": 0.5, "Flying": 2, "Bug": 2, "Steel": 0.5},
    "Ghost":    {"Normal": 0, "Psychic": 2, "Ghost": 2, "Dark": 0.5},
    "Dragon":   {"Dragon": 2, "Steel": 0.5, "Fairy": 0},
    "Dark":     {"Fighting": 0.5, "Psychic": 2, "Ghost": 2, "Dark": 0.5, "Fairy": 0.5},
    "Steel":    {"Fire": 0.5, "Water": 0.5, "Electric": 0.5, "Ice": 2, "Rock": 2, "Steel": 0.5, "Fairy": 2},
    "Fairy":    {"Fire": 0.5, "Fighting": 2, "Poison": 0.5, "Dragon": 2, "Dark": 2, "Steel": 0.5},
}


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").casefold())


def load_our_names() -> list[str]:
    text = MAIN.read_text(encoding="utf-8")
    start = text.index('POKEMON_NAMES = """') + len('POKEMON_NAMES = """')
    end = text.index('"""', start)
    block = text[start:end]
    return [x.strip() for x in block.replace("\n", "").split(",") if x.strip()]


def load_csv_types(path: Path) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    with path.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = (row.get("Name") or "").strip()
            form = (row.get("Form") or "").strip()
            t1 = (row.get("Type1") or "").strip()
            t2 = (row.get("Type2") or "").strip()
            if not name or not t1:
                continue
            # Prefer base / blank form as canonical for our list names.
            types = tuple(t for t in (t1, t2) if t and t != " ")
            key = norm(name)
            if form and form not in ("", " ", "Base", "Normal"):
                # Only overwrite if we don't have a base entry yet.
                if key not in out:
                    out[key] = types
                continue
            out[key] = types
    return out


def main() -> None:
    csv_path = ROOT / "Pokemon.csv"
    gen9 = ROOT / "_gen09.csv"
    if not csv_path.exists():
        raise SystemExit("Pokemon.csv missing")
    data = load_csv_types(csv_path)
    if gen9.exists():
        data.update(load_csv_types(gen9))

    our = load_our_names()
    mapped: dict[str, tuple[str, ...]] = {}
    missing: list[str] = []
    for name in our:
        types = data.get(norm(name))
        if not types:
            # Common OCR-friendly aliases
            aliases = {
                "nidoranf": "nidoran",
                "nidoranm": "nidoran",
                "farfetchd": "farfetchd",
                "sirfetchd": "sirfetchd",
                "mrmime": "mrmime",
                "mimejr": "mimejr",
                "typenull": "typenull",
                "jangmoo": "jangmoo",
                "hakamoo": "hakamoo",
                "kommoo": "kommoo",
                "flabebe": "flabebe",
            }
            types = data.get(aliases.get(norm(name), ""))
        if types:
            mapped[name] = types
        else:
            missing.append(name)

    # Manual fills for names that often differ in CSVs
    manual = {
        "Nidoran♀": ("Poison",),
        "Nidoran♂": ("Poison",),
        "Farfetch'd": ("Normal", "Flying"),
        "Sirfetch'd": ("Fighting",),
        "Mr. Mime": ("Psychic", "Fairy"),
        "Mime Jr.": ("Psychic", "Fairy"),
        "Mr. Rime": ("Ice", "Psychic"),
        "Type: Null": ("Normal",),
        "Jangmo-o": ("Dragon",),
        "Hakamo-o": ("Dragon", "Fighting"),
        "Kommo-o": ("Dragon", "Fighting"),
        "Flabébé": ("Fairy",),
        "Ho-Oh": ("Fire", "Flying"),
        "Porygon-Z": ("Normal",),
        "Porygon2": ("Normal",),
        "Great Tusk": ("Ground", "Fighting"),
        "Scream Tail": ("Fairy", "Psychic"),
        "Brute Bonnet": ("Grass", "Dark"),
        "Flutter Mane": ("Ghost", "Fairy"),
        "Slither Wing": ("Bug", "Fighting"),
        "Sandy Shocks": ("Electric", "Ground"),
        "Iron Treads": ("Ground", "Steel"),
        "Iron Bundle": ("Ice", "Water"),
        "Iron Hands": ("Fighting", "Electric"),
        "Iron Jugulis": ("Dark", "Flying"),
        "Iron Moth": ("Fire", "Poison"),
        "Iron Thorns": ("Rock", "Electric"),
        "Roaring Moon": ("Dragon", "Dark"),
        "Iron Valiant": ("Fairy", "Fighting"),
        "Walking Wake": ("Water", "Dragon"),
        "Iron Leaves": ("Grass", "Psychic"),
        "Gouging Fire": ("Fire", "Dragon"),
        "Raging Bolt": ("Electric", "Dragon"),
        "Iron Boulder": ("Rock", "Psychic"),
        "Iron Crown": ("Steel", "Psychic"),
        "Wo-Chien": ("Dark", "Grass"),
        "Chien-Pao": ("Dark", "Ice"),
        "Ting-Lu": ("Dark", "Ground"),
        "Chi-Yu": ("Dark", "Fire"),
        "Tapu Koko": ("Electric", "Fairy"),
        "Tapu Lele": ("Psychic", "Fairy"),
        "Tapu Bulu": ("Grass", "Fairy"),
        "Tapu Fini": ("Water", "Fairy"),
    }
    for name, types in manual.items():
        if name in our:
            mapped[name] = types

    missing = [n for n in our if n not in mapped]
    print(f"mapped {len(mapped)}/{len(our)} missing {len(missing)}")
    if missing[:30]:
        print("missing sample:", missing[:30])

    lines = [
        '"""PvP type chart + species typings. Separate from farm bot logic."""',
        "from __future__ import annotations",
        "",
        "TYPES: tuple[str, ...] = (",
        "    " + ", ".join(f'"{t}"' for t in TYPES),
        ")",
        "",
        "# Attacking type -> defending type -> multiplier (missing = 1.0)",
        "TYPE_CHART: dict[str, dict[str, float]] = {",
    ]
    for atk, defenses in CHART.items():
        inner = ", ".join(f'"{d}": {m}' for d, m in defenses.items())
        lines.append(f'    "{atk}": {{{inner}}},')
    lines.append("}")
    lines.append("")
    lines.append("# Species display name -> typing (1 or 2 types)")
    lines.append("POKEMON_TYPES: dict[str, tuple[str, ...]] = {")
    for name in our:
        if name not in mapped:
            continue
        types = mapped[name]
        tup = ", ".join(f'"{t}"' for t in types) + ("," if len(types) == 1 else "")
        lines.append(f'    "{name}": ({tup}),')
    lines.append("}")
    lines.append("")
    lines.append(
        '''
def _mult(attack: str, defend: str) -> float:
    return float(TYPE_CHART.get(attack, {}).get(defend, 1.0))


def effectiveness_vs(defender_types: tuple[str, ...] | list[str]) -> dict[str, list[str]]:
    """Return attack types grouped by multiplier against the defender."""
    defs = [t for t in defender_types if t]
    if not defs:
        return {"x4": [], "x2": [], "x0.5": [], "x0.25": [], "x0": []}
    buckets: dict[float, list[str]] = {4.0: [], 2.0: [], 0.5: [], 0.25: [], 0.0: []}
    for atk in TYPES:
        m = 1.0
        for d in defs:
            m *= _mult(atk, d)
        if m in buckets:
            buckets[m].append(atk)
    return {
        "x4": buckets[4.0],
        "x2": buckets[2.0],
        "x0.5": buckets[0.5],
        "x0.25": buckets[0.25],
        "x0": buckets[0.0],
    }


def lookup_types(species: str) -> tuple[str, ...]:
    if not species:
        return ()
    if species in POKEMON_TYPES:
        return POKEMON_TYPES[species]
    key = species.casefold().strip()
    for name, types in POKEMON_TYPES.items():
        if name.casefold() == key:
            return types
    return ()


def format_matchup(species: str, types: tuple[str, ...] | None = None) -> str:
    types = types or lookup_types(species)
    if not types:
        return f"{species or '?'}\\n(no type data)"
    type_line = " / ".join(types)
    eff = effectiveness_vs(types)
    lines = [f"{species.upper()}  •  {type_line.upper()}"]
    if eff["x4"]:
        lines.append("WEAK ×4:  " + ", ".join(t.upper() for t in eff["x4"]))
    if eff["x2"]:
        lines.append("WEAK ×2:  " + ", ".join(t.upper() for t in eff["x2"]))
    if eff["x0.5"]:
        lines.append("RESIST ½: " + ", ".join(t.upper() for t in eff["x0.5"]))
    if eff["x0.25"]:
        lines.append("RESIST ¼: " + ", ".join(t.upper() for t in eff["x0.25"]))
    if eff["x0"]:
        lines.append("IMMUNE:   " + ", ".join(t.upper() for t in eff["x0"]))
    if not any(eff[k] for k in ("x4", "x2", "x0.5", "x0.25", "x0")):
        lines.append("(no special matchups)")
    return "\\n".join(lines)
'''.strip()
    )
    OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("wrote", OUT, "bytes", OUT.stat().st_size)


if __name__ == "__main__":
    main()
