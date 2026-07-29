
from __future__ import annotations

import json
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pynput import keyboard, mouse
from pynput.keyboard import Key
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

import customtkinter as ctk
import cv2
import mss
import numpy as np
import pyautogui
import pygetwindow as gw
from PIL import Image, ImageTk
from rapidfuzz import fuzz, process
from rapidocr_onnxruntime import RapidOCR

import updater as app_updater
from pvp_helper import PvpNameReader, PvpOverlay, PvpScanner

import tkinter as tk

APP_NAME = "Whiskey Mike's Farmin Trap"


def _app_dir() -> Path:
    # When frozen (portable .exe), keep everything next to the executable.
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _app_dir()
# All created files live here so the Desktop only has the install folder / exe,
# and updates never overwrite calibration settings.
DATA_DIR = BASE_DIR / "FarminTrap_Data"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_DIR = DATA_DIR / "logs"
SHOT_DIR = DATA_DIR / "screenshots"
UPDATE_DIR = DATA_DIR / "updates"


def _migrate_legacy_data() -> None:
    """Move older loose Desktop files into FarminTrap_Data if needed."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)

    legacy_config = BASE_DIR / "config.json"
    if legacy_config.exists() and not CONFIG_PATH.exists():
        try:
            legacy_config.replace(CONFIG_PATH)
        except Exception:
            try:
                shutil.copy2(legacy_config, CONFIG_PATH)
            except Exception:
                pass

    for name in ("logs", "screenshots"):
        legacy = BASE_DIR / name
        target = DATA_DIR / name
        if legacy.is_dir() and legacy.resolve() != target.resolve():
            try:
                for item in legacy.iterdir():
                    dest = target / item.name
                    if not dest.exists():
                        shutil.move(str(item), str(dest))
                # Remove empty leftover folder when safe
                if not any(legacy.iterdir()):
                    legacy.rmdir()
            except Exception:
                pass


_migrate_legacy_data()
APP_LOG_PATH = LOG_DIR / "farmin_trap.log"
CONFIG_BAK_PATH = DATA_DIR / "config.json.bak"


def _point_dict_set(d: dict | None) -> bool:
    if not isinstance(d, dict):
        return False
    return not (int(d.get("x", 0) or 0) == 0 and int(d.get("y", 0) or 0) == 0)


def _region_dict_set(d: dict | None) -> bool:
    if not isinstance(d, dict):
        return False
    return int(d.get("w", 0) or 0) > 5 and int(d.get("h", 0) or 0) > 5


def settings_dict_calibrated(raw: dict | None) -> bool:
    """True when config has real click/region calibrations (not a blank wipe)."""
    if not isinstance(raw, dict):
        return False
    if _point_dict_set(raw.get("fight_point")) or _point_dict_set(raw.get("run_point")):
        return True
    if _region_dict_set(raw.get("battle_region")) or _region_dict_set(raw.get("name_region")):
        return True
    if _region_dict_set(raw.get("farm_region")) or _region_dict_set(raw.get("snipes_region")):
        return True
    if _point_dict_set(raw.get("snipes_click_point")):
        return True
    return False


def _iter_config_backup_paths() -> list[Path]:
    """Candidate recovery files — never touch the live config until we pick one."""
    names = (
        "config.json.bak",
        "config.json.bak_recovered",
        "config.json.prev",
    )
    out: list[Path] = []
    for name in names:
        p = DATA_DIR / name
        if p.exists():
            out.append(p)
    # Newest timestamped backups next.
    try:
        stamped = sorted(
            DATA_DIR.glob("config.json.bak.*"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        out.extend(stamped)
    except Exception:
        pass
    return out


def _read_json_dict(path: Path) -> dict | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _backup_calibrated_config() -> None:
    """Copy live config.json → .bak when it still has calibrations."""
    if not CONFIG_PATH.exists():
        return
    raw = _read_json_dict(CONFIG_PATH)
    if not settings_dict_calibrated(raw):
        return
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(CONFIG_PATH, CONFIG_BAK_PATH)
    except Exception:
        pass


def _recover_calibrated_config() -> dict | None:
    """If live config is missing/wiped, restore the best calibrated backup."""
    live = _read_json_dict(CONFIG_PATH) if CONFIG_PATH.exists() else None
    if settings_dict_calibrated(live):
        return live
    for path in _iter_config_backup_paths():
        cand = _read_json_dict(path)
        if settings_dict_calibrated(cand):
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                # Keep the wiped live file for forensics, then restore.
                if CONFIG_PATH.exists():
                    try:
                        wiped = DATA_DIR / "config.json.wiped_backup"
                        if not wiped.exists():
                            shutil.copy2(CONFIG_PATH, wiped)
                    except Exception:
                        pass
                CONFIG_PATH.write_text(
                    json.dumps(cand, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                app_log(f"Restored calibrations from backup: {path.name}")
            except Exception:
                pass
            return cand
    return live


def app_log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} | {message}"
    try:
        with APP_LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


BALL_ALIASES = {
    "Poké Ball": ("poké ball", "poke ball", "pokeball", "poke-ball"),
    "Great Ball": ("great ball", "greatball", "great-ball"),
    "Ultra Ball": ("ultra ball", "ultraball", "ultra-ball"),
}


def _resource_path(*parts: str) -> Path:
    """Resolve bundled assets in both source and frozen (PyInstaller) builds."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS).joinpath(*parts)
    return Path(__file__).resolve().parent.joinpath(*parts)

ctk.set_appearance_mode("dark")
pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05

COLORS = {
    "bg": "#07070A",
    "panel": "#111116",
    "panel2": "#17171E",
    "glass": "#1D1B28",
    "purple": "#8B5CF6",
    "purple2": "#6D28D9",
    "purple3": "#2E1065",
    "text": "#F4F4F5",
    "muted": "#A1A1AA",
    "danger": "#DC2626",
    "success": "#22C55E",
    "warning": "#F59E0B",
    "matrix": "#22C55E",
    "matrix_dim": "#14532D",
    "matrix_head": "#BBF7D0",
    "matrix_word": "#C4B5FD",
    "matrix_glow": "#A855F7",
    "matrix_glow_soft": "#7C3AED",
    "matrix_glow_core": "#E9D5FF",
}

# National Pokédex through Gen IX. Keeping this list built in means no separate data file is needed.
POKEMON_NAMES = """
Bulbasaur,Ivysaur,Venusaur,Charmander,Charmeleon,Charizard,Squirtle,Wartortle,Blastoise,Caterpie,Metapod,Butterfree,
Weedle,Kakuna,Beedrill,Pidgey,Pidgeotto,Pidgeot,Rattata,Raticate,Spearow,Fearow,Ekans,Arbok,Pikachu,Raichu,Sandshrew,
Sandslash,Nidoran♀,Nidorina,Nidoqueen,Nidoran♂,Nidorino,Nidoking,Clefairy,Clefable,Vulpix,Ninetales,Jigglypuff,Wigglytuff,
Zubat,Golbat,Oddish,Gloom,Vileplume,Paras,Parasect,Venonat,Venomoth,Diglett,Dugtrio,Meowth,Persian,Psyduck,Golduck,Mankey,
Primeape,Growlithe,Arcanine,Poliwag,Poliwhirl,Poliwrath,Abra,Kadabra,Alakazam,Machop,Machoke,Machamp,Bellsprout,Weepinbell,
Victreebel,Tentacool,Tentacruel,Geodude,Graveler,Golem,Ponyta,Rapidash,Slowpoke,Slowbro,Magnemite,Magneton,Farfetch'd,Doduo,
Dodrio,Seel,Dewgong,Grimer,Muk,Shellder,Cloyster,Gastly,Haunter,Gengar,Onix,Drowzee,Hypno,Krabby,Kingler,Voltorb,Electrode,
Exeggcute,Exeggutor,Cubone,Marowak,Hitmonlee,Hitmonchan,Lickitung,Koffing,Weezing,Rhyhorn,Rhydon,Chansey,Tangela,Kangaskhan,
Horsea,Seadra,Goldeen,Seaking,Staryu,Starmie,Mr. Mime,Scyther,Jynx,Electabuzz,Magmar,Pinsir,Tauros,Magikarp,Gyarados,Lapras,
Ditto,Eevee,Vaporeon,Jolteon,Flareon,Porygon,Omanyte,Omastar,Kabuto,Kabutops,Aerodactyl,Snorlax,Articuno,Zapdos,Moltres,
Dratini,Dragonair,Dragonite,Mewtwo,Mew,Chikorita,Bayleef,Meganium,Cyndaquil,Quilava,Typhlosion,Totodile,Croconaw,Feraligatr,
Sentret,Furret,Hoothoot,Noctowl,Ledyba,Ledian,Spinarak,Ariados,Crobat,Chinchou,Lanturn,Pichu,Cleffa,Igglybuff,Togepi,Togetic,
Natu,Xatu,Mareep,Flaaffy,Ampharos,Bellossom,Marill,Azumarill,Sudowoodo,Politoed,Hoppip,Skiploom,Jumpluff,Aipom,Sunkern,
Sunflora,Yanma,Wooper,Quagsire,Espeon,Umbreon,Murkrow,Slowking,Misdreavus,Unown,Wobbuffet,Girafarig,Pineco,Forretress,
Dunsparce,Gligar,Steelix,Snubbull,Granbull,Qwilfish,Scizor,Shuckle,Heracross,Sneasel,Teddiursa,Ursaring,Slugma,Magcargo,
Swinub,Piloswine,Corsola,Remoraid,Octillery,Delibird,Mantine,Skarmory,Houndour,Houndoom,Kingdra,Phanpy,Donphan,Porygon2,
Stantler,Smeargle,Tyrogue,Hitmontop,Smoochum,Elekid,Magby,Miltank,Blissey,Raikou,Entei,Suicune,Larvitar,Pupitar,Tyranitar,
Lugia,Ho-Oh,Celebi,Treecko,Grovyle,Sceptile,Torchic,Combusken,Blaziken,Mudkip,Marshtomp,Swampert,Poochyena,Mightyena,
Zigzagoon,Linoone,Wurmple,Silcoon,Beautifly,Cascoon,Dustox,Lotad,Lombre,Ludicolo,Seedot,Nuzleaf,Shiftry,Taillow,Swellow,
Wingull,Pelipper,Ralts,Kirlia,Gardevoir,Surskit,Masquerain,Shroomish,Breloom,Slakoth,Vigoroth,Slaking,Nincada,Ninjask,
Shedinja,Whismur,Loudred,Exploud,Makuhita,Hariyama,Azurill,Nosepass,Skitty,Delcatty,Sableye,Mawile,Aron,Lairon,Aggron,
Meditite,Medicham,Electrike,Manectric,Plusle,Minun,Volbeat,Illumise,Roselia,Gulpin,Swalot,Carvanha,Sharpedo,Wailmer,Wailord,
Numel,Camerupt,Torkoal,Spoink,Grumpig,Spinda,Trapinch,Vibrava,Flygon,Cacnea,Cacturne,Swablu,Altaria,Zangoose,Seviper,
Lunatone,Solrock,Barboach,Whiscash,Corphish,Crawdaunt,Baltoy,Claydol,Lileep,Cradily,Anorith,Armaldo,Feebas,Milotic,
Castform,Kecleon,Shuppet,Banette,Duskull,Dusclops,Tropius,Chimecho,Absol,Wynaut,Snorunt,Glalie,Spheal,Sealeo,Walrein,
Clamperl,Huntail,Gorebyss,Relicanth,Luvdisc,Bagon,Shelgon,Salamence,Beldum,Metang,Metagross,Regirock,Regice,Registeel,
Latias,Latios,Kyogre,Groudon,Rayquaza,Jirachi,Deoxys,Turtwig,Grotle,Torterra,Chimchar,Monferno,Infernape,Piplup,Prinplup,
Empoleon,Starly,Staravia,Staraptor,Bidoof,Bibarel,Kricketot,Kricketune,Shinx,Luxio,Luxray,Budew,Roserade,Cranidos,Rampardos,
Shieldon,Bastiodon,Burmy,Wormadam,Mothim,Combee,Vespiquen,Pachirisu,Buizel,Floatzel,Cherubi,Cherrim,Shellos,Gastrodon,
Ambipom,Drifloon,Drifblim,Buneary,Lopunny,Mismagius,Honchkrow,Glameow,Purugly,Chingling,Stunky,Skuntank,Bronzor,Bronzong,
Bonsly,Mime Jr.,Happiny,Chatot,Spiritomb,Gible,Gabite,Garchomp,Munchlax,Riolu,Lucario,Hippopotas,Hippowdon,Skorupi,Drapion,
Croagunk,Toxicroak,Carnivine,Finneon,Lumineon,Mantyke,Snover,Abomasnow,Weavile,Magnezone,Lickilicky,Rhyperior,Tangrowth,
Electivire,Magmortar,Togekiss,Yanmega,Leafeon,Glaceon,Gliscor,Mamoswine,Porygon-Z,Gallade,Probopass,Dusknoir,Froslass,
Rotom,Uxie,Mesprit,Azelf,Dialga,Palkia,Heatran,Regigigas,Giratina,Cresselia,Phione,Manaphy,Darkrai,Shaymin,Arceus,Victini,
Snivy,Servine,Serperior,Tepig,Pignite,Emboar,Oshawott,Dewott,Samurott,Patrat,Watchog,Lillipup,Herdier,Stoutland,Purrloin,
Liepard,Pansage,Simisage,Pansear,Simisear,Panpour,Simipour,Munna,Musharna,Pidove,Tranquill,Unfezant,Blitzle,Zebstrika,
Roggenrola,Boldore,Gigalith,Woobat,Swoobat,Drilbur,Excadrill,Audino,Timburr,Gurdurr,Conkeldurr,Tympole,Palpitoad,Seismitoad,
Throh,Sawk,Sewaddle,Swadloon,Leavanny,Venipede,Whirlipede,Scolipede,Cottonee,Whimsicott,Petilil,Lilligant,Basculin,Sandile,
Krokorok,Krookodile,Darumaka,Darmanitan,Maractus,Dwebble,Crustle,Scraggy,Scrafty,Sigilyph,Yamask,Cofagrigus,Tirtouga,
Carracosta,Archen,Archeops,Trubbish,Garbodor,Zorua,Zoroark,Minccino,Cinccino,Gothita,Gothorita,Gothitelle,Solosis,Duosion,
Reuniclus,Ducklett,Swanna,Vanillite,Vanillish,Vanilluxe,Deerling,Sawsbuck,Emolga,Karrablast,Escavalier,Foongus,Amoonguss,
Frillish,Jellicent,Alomomola,Joltik,Galvantula,Ferroseed,Ferrothorn,Klink,Klang,Klinklang,Tynamo,Eelektrik,Eelektross,
Elgyem,Beheeyem,Litwick,Lampent,Chandelure,Axew,Fraxure,Haxorus,Cubchoo,Beartic,Cryogonal,Shelmet,Accelgor,Stunfisk,
Mienfoo,Mienshao,Druddigon,Golett,Golurk,Pawniard,Bisharp,Bouffalant,Rufflet,Braviary,Vullaby,Mandibuzz,Heatmor,Durant,
Deino,Zweilous,Hydreigon,Larvesta,Volcarona,Cobalion,Terrakion,Virizion,Tornadus,Thundurus,Reshiram,Zekrom,Landorus,
Kyurem,Keldeo,Meloetta,Genesect,Chespin,Quilladin,Chesnaught,Fennekin,Braixen,Delphox,Froakie,Frogadier,Greninja,Bunnelby,
Diggersby,Fletchling,Fletchinder,Talonflame,Scatterbug,Spewpa,Vivillon,Litleo,Pyroar,Flabébé,Floette,Florges,Skiddo,
Gogoat,Pancham,Pangoro,Furfrou,Espurr,Meowstic,Honedge,Doublade,Aegislash,Spritzee,Aromatisse,Swirlix,Slurpuff,Inkay,
Malamar,Binacle,Barbaracle,Skrelp,Dragalge,Clauncher,Clawitzer,Helioptile,Heliolisk,Tyrunt,Tyrantrum,Amaura,Aurorus,
Sylveon,Hawlucha,Dedenne,Carbink,Goomy,Sliggoo,Goodra,Klefki,Phantump,Trevenant,Pumpkaboo,Gourgeist,Bergmite,Avalugg,
Noibat,Noivern,Xerneas,Yveltal,Zygarde,Diancie,Hoopa,Volcanion,Rowlet,Dartrix,Decidueye,Litten,Torracat,Incineroar,
Popplio,Brionne,Primarina,Pikipek,Trumbeak,Toucannon,Yungoos,Gumshoos,Grubbin,Charjabug,Vikavolt,Crabrawler,Crabominable,
Oricorio,Cutiefly,Ribombee,Rockruff,Lycanroc,Wishiwashi,Mareanie,Toxapex,Mudbray,Mudsdale,Dewpider,Araquanid,Fomantis,
Lurantis,Morelull,Shiinotic,Salandit,Salazzle,Stufful,Bewear,Bounsweet,Steenee,Tsareena,Comfey,Oranguru,Passimian,Wimpod,
Golisopod,Sandygast,Palossand,Pyukumuku,Type: Null,Silvally,Minior,Komala,Turtonator,Togedemaru,Mimikyu,Bruxish,Drampa,
Dhelmise,Jangmo-o,Hakamo-o,Kommo-o,Tapu Koko,Tapu Lele,Tapu Bulu,Tapu Fini,Cosmog,Cosmoem,Solgaleo,Lunala,Nihilego,
Buzzwole,Pheromosa,Xurkitree,Celesteela,Kartana,Guzzlord,Necrozma,Magearna,Marshadow,Poipole,Naganadel,Stakataka,
Blacephalon,Zeraora,Meltan,Melmetal,Grookey,Thwackey,Rillaboom,Scorbunny,Raboot,Cinderace,Sobble,Drizzile,Inteleon,
Skwovet,Greedent,Rookidee,Corvisquire,Corviknight,Blipbug,Dottler,Orbeetle,Nickit,Thievul,Gossifleur,Eldegoss,Wooloo,
Dubwool,Chewtle,Drednaw,Yamper,Boltund,Rolycoly,Carkol,Coalossal,Applin,Flapple,Appletun,Silicobra,Sandaconda,Cramorant,
Arrokuda,Barraskewda,Toxel,Toxtricity,Sizzlipede,Centiskorch,Clobbopus,Grapploct,Sinistea,Polteageist,Hatenna,Hattrem,
Hatterene,Impidimp,Morgrem,Grimmsnarl,Obstagoon,Perrserker,Cursola,Sirfetch'd,Mr. Rime,Runerigus,Milcery,Alcremie,Falinks,
Pincurchin,Snom,Frosmoth,Stonjourner,Eiscue,Indeedee,Morpeko,Cufant,Copperajah,Dracozolt,Arctozolt,Dracovish,Arctovish,
Duraludon,Dreepy,Drakloak,Dragapult,Zacian,Zamazenta,Eternatus,Kubfu,Urshifu,Zarude,Regieleki,Regidrago,Glastrier,
Spectrier,Calyrex,Wyrdeer,Kleavor,Ursaluna,Basculegion,Sneasler,Overqwil,Enamorus,Sprigatito,Floragato,Meowscarada,
Fuecoco,Crocalor,Skeledirge,Quaxly,Quaxwell,Quaquaval,Lechonk,Oinkologne,Tarountula,Spidops,Nymble,Lokix,Pawmi,Pawmo,
Pawmot,Tandemaus,Maushold,Fidough,Dachsbun,Smoliv,Dolliv,Arboliva,Squawkabilly,Nacli,Naclstack,Garganacl,Charcadet,
Armarouge,Ceruledge,Tadbulb,Bellibolt,Wattrel,Kilowattrel,Maschiff,Mabosstiff,Shroodle,Grafaiai,Bramblin,Brambleghast,
Toedscool,Toedscruel,Klawf,Capsakid,Scovillain,Rellor,Rabsca,Flittle,Espathra,Tinkatink,Tinkatuff,Tinkaton,Wiglett,
Wugtrio,Bombirdier,Finizen,Palafin,Varoom,Revavroom,Cyclizar,Orthworm,Glimmet,Glimmora,Greavard,Houndstone,Flamigo,
Cetoddle,Cetitan,Veluza,Dondozo,Tatsugiri,Annihilape,Clodsire,Farigiraf,Dudunsparce,Kingambit,Great Tusk,Scream Tail,
Brute Bonnet,Flutter Mane,Slither Wing,Sandy Shocks,Iron Treads,Iron Bundle,Iron Hands,Iron Jugulis,Iron Moth,Iron Thorns,
Frigibax,Arctibax,Baxcalibur,Gimmighoul,Gholdengo,Wo-Chien,Chien-Pao,Ting-Lu,Chi-Yu,Roaring Moon,Iron Valiant,Koraidon,
Miraidon,Walking Wake,Iron Leaves,Dipplin,Poltchageist,Sinistcha,Okidogi,Munkidori,Fezandipiti,Ogerpon,Archaludon,
Hydrapple,Gouging Fire,Raging Bolt,Iron Boulder,Iron Crown,Terapagos,Pecharunt
"""
POKEMON = [x.strip() for x in POKEMON_NAMES.replace("\n", "").split(",") if x.strip()]

# Same-line relatives often get swapped by OCR (Magnezone ↔ Magneton, etc.).
# Never flee a hunt target just because OCR picked a line-mate.
EVOLUTION_LINES: tuple[tuple[str, ...], ...] = (
    ("Magnemite", "Magneton", "Magnezone"),
    ("Mankey", "Primeape", "Annihilape"),
    ("Bellsprout", "Weepinbell", "Victreebel"),
    ("Caterpie", "Metapod", "Butterfree"),
    ("Weedle", "Kakuna", "Beedrill"),
    ("Pidgey", "Pidgeotto", "Pidgeot"),
    ("Nidoran♀", "Nidorina", "Nidoqueen"),
    ("Nidoran♂", "Nidorino", "Nidoking"),
    ("Zubat", "Golbat", "Crobat"),
    ("Oddish", "Gloom", "Vileplume", "Bellossom"),
    ("Poliwag", "Poliwhirl", "Poliwrath", "Politoed"),
    ("Abra", "Kadabra", "Alakazam"),
    ("Machop", "Machoke", "Machamp"),
    ("Geodude", "Graveler", "Golem"),
    ("Gastly", "Haunter", "Gengar"),
    ("Rattata", "Raticate"),
    ("Spearow", "Fearow"),
    ("Ekans", "Arbok"),
    ("Sandshrew", "Sandslash"),
    ("Vulpix", "Ninetales"),
    ("Jigglypuff", "Wigglytuff"),
    ("Meowth", "Persian", "Perrserker"),
    ("Psyduck", "Golduck"),
    ("Growlithe", "Arcanine"),
    ("Tentacool", "Tentacruel"),
    ("Ponyta", "Rapidash"),
    ("Slowpoke", "Slowbro", "Slowking"),
    ("Doduo", "Dodrio"),
    ("Seel", "Dewgong"),
    ("Grimer", "Muk"),
    ("Shellder", "Cloyster"),
    ("Drowzee", "Hypno"),
    ("Krabby", "Kingler"),
    ("Voltorb", "Electrode"),
    ("Exeggcute", "Exeggutor"),
    ("Cubone", "Marowak"),
    ("Koffing", "Weezing"),
    ("Rhyhorn", "Rhydon", "Rhyperior"),
    ("Horsea", "Seadra", "Kingdra"),
    ("Goldeen", "Seaking"),
    ("Staryu", "Starmie"),
    ("Magikarp", "Gyarados"),
    ("Eevee", "Vaporeon", "Jolteon", "Flareon", "Espeon", "Umbreon", "Leafeon", "Glaceon", "Sylveon"),
    ("Omanyte", "Omastar"),
    ("Kabuto", "Kabutops"),
    ("Dratini", "Dragonair", "Dragonite"),
    ("Chikorita", "Bayleef", "Meganium"),
    ("Cyndaquil", "Quilava", "Typhlosion"),
    ("Totodile", "Croconaw", "Feraligatr"),
    ("Sentret", "Furret"),
    ("Hoothoot", "Noctowl"),
    ("Ledyba", "Ledian"),
    ("Spinarak", "Ariados"),
    ("Chinchou", "Lanturn"),
    ("Pichu", "Pikachu", "Raichu"),
    ("Cleffa", "Clefairy", "Clefable"),
    ("Igglybuff", "Jigglypuff", "Wigglytuff"),
    ("Togepi", "Togetic", "Togekiss"),
    ("Natu", "Xatu"),
    ("Mareep", "Flaaffy", "Ampharos"),
    ("Marill", "Azumarill"),
    ("Hoppip", "Skiploom", "Jumpluff"),
    ("Sunkern", "Sunflora"),
    ("Wooper", "Quagsire", "Clodsire"),
    ("Pineco", "Forretress"),
    ("Snubbull", "Granbull"),
    ("Teddiursa", "Ursaring", "Ursaluna"),
    ("Slugma", "Magcargo"),
    ("Swinub", "Piloswine", "Mamoswine"),
    ("Remoraid", "Octillery"),
    ("Houndour", "Houndoom"),
    ("Phanpy", "Donphan"),
    ("Larvitar", "Pupitar", "Tyranitar"),
)


def _compact_alnum(text: str) -> str:
    return "".join(ch for ch in (text or "").casefold() if ch.isalnum())


def _ocr_supports_species(raw_name: str, species: str) -> bool:
    """True only when OCR text actually looks like that species (not a WRatio hallucination).

    Classic failure: '.' / 'Mr' / 'Mime' → Mr. Mime at ~90%+ and false Run from Magnezone.
    """
    if not raw_name or not species:
        return False
    rc = _compact_alnum(raw_name)
    sc = _compact_alnum(species)
    if len(rc) < 4 or not sc:
        return False
    # Punctuation / title names need their distinctive stem in the OCR.
    if sc in ("mrmime", "mrrime"):
        return ("mr" in rc and "mime" in rc) or ("mr" in rc and "rime" in rc) or rc == sc
    if sc == "mimejr":
        return "mime" in rc and ("jr" in rc or "junior" in rc or rc == sc)
    if rc == sc:
        return True
    # Prefer real letter overlap over fuzzy beauty contests.
    if len(rc) >= 5 and (rc in sc or sc in rc):
        return True
    ratio = int(fuzz.ratio(rc, sc))
    if ratio >= 78:
        return True
    if len(rc) >= max(5, len(sc) - 1) and int(fuzz.partial_ratio(rc, sc)) >= 90:
        return True
    return False


def _evo_line_mates(species: str) -> tuple[str, ...]:
    key = (species or "").casefold().strip()
    if not key:
        return ()
    for line in EVOLUTION_LINES:
        if any(n.casefold() == key for n in line):
            return line
    return ()


def _same_evo_line(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a.casefold() == b.casefold():
        return True
    mates = _evo_line_mates(a)
    return bool(mates) and any(n.casefold() == b.casefold() for n in mates)


@dataclass
class Region:
    x: int = 0
    y: int = 0
    w: int = 0
    h: int = 0

    def valid(self) -> bool:
        return self.w > 5 and self.h > 5


@dataclass
class Point:
    x: int = 0
    y: int = 0

    def valid(self) -> bool:
        # Allow negative coords (2nd monitor left of primary). Unset = 0,0 only.
        return not (self.x == 0 and self.y == 0)


@dataclass
class Settings:
    game_window_title: str = ""
    target_pokemon: str = "Pikachu"
    target_pokemon_2: str = ""
    catch_goal: int = 10
    catch_any_shiny: bool = True
    shinies_count_toward_goal: bool = True
    # Wild Bellsprout can trap you — optionally KO with a Fight move instead of fleeing.
    ko_bellsprout_instead_of_flee: bool = False
    # Grind mode: KO every non-target (non-shiny) encounter instead of Run.
    ko_trash_instead_of_flee: bool = False
    # When False, skip Fight/False Swipe and go straight to balls.
    use_false_swipe: bool = True
    # Hard cap — always switch to balls after this many False Swipes (HP is only an early exit).
    max_false_swipes: int = 3
    # Soften robotic timing / click precision when enabled.
    humanize_inputs: bool = False

    movement_mode: str = "Horizontal"
    movement_keys: str = "Arrows"  # Arrows | WASD
    left_steps: int = 4
    right_steps: int = 4
    up_steps: int = 0
    down_steps: int = 0
    step_delay: float = 0.03
    step_hold: float = 0.045

    fight_point: Point = field(default_factory=Point)
    run_point: Point = field(default_factory=Point)
    false_swipe_point: Point = field(default_factory=Point)
    bellsprout_ko_point: Point = field(default_factory=Point)
    items_point: Point = field(default_factory=Point)
    pokeball_point: Point = field(default_factory=Point)
    greatball_point: Point = field(default_factory=Point)
    ultraball_point: Point = field(default_factory=Point)

    # Ball policy — never auto-upgrade to a more expensive ball unless allowed.
    allow_poke_ball: bool = True
    allow_great_ball: bool = False
    allow_ultra_ball: bool = False
    # Comma-separated priority, highest first. Example: "Poké Ball,Great Ball,Ultra Ball"
    ball_priority: str = "Poké Ball,Great Ball,Ultra Ball"
    stop_when_ball_unavailable: bool = True

    action_delay: float = 0.55
    battle_timeout: float = 18.0
    capture_retry_limit: int = 12

    battle_region: Region = field(default_factory=Region)
    name_region: Region = field(default_factory=Region)
    shiny_region: Region = field(default_factory=Region)
    hp_region: Region = field(default_factory=Region)
    message_region: Region = field(default_factory=Region)
    # Bag item name OCR (after opening Items) — used to confirm ball type before clicking.
    ball_name_region: Region = field(default_factory=Region)
    # Optional: when set, soft-leash random walking to stay near the start tile.
    farm_region: Region = field(default_factory=Region)

    # PvP Helper — dedicated OCR boxes (NOT the farm name_region).
    pvp_opponent_region: Region = field(default_factory=Region)
    pvp_my_region: Region = field(default_factory=Region)

    # WM Snipes — watch a (possibly 2nd-monitor) box for "add me" loot / treasure prompts.
    snipes_enabled: bool = False
    snipes_region: Region = field(default_factory=Region)
    snipes_click_point: Point = field(default_factory=Point)
    snipes_text_hint: str = "add me"
    snipes_poll_sec: float = 1.5
    snipes_cooldown_sec: float = 40.0

    battle_text_hint: str = "fight"
    caught_text_hint: str = "caught"
    escaped_text_hint: str = "got away"
    shiny_text_hint: str = "shiny"
    ocr_match_threshold: int = 78
    hp_low_threshold: float = 0.25

    def catch_targets(self) -> list[str]:
        targets = []
        seen = set()
        for name in (self.target_pokemon, self.target_pokemon_2):
            clean = (name or "").strip()
            key = clean.casefold()
            if clean and key not in seen:
                seen.add(key)
                targets.append(clean)
        return targets

    def allowed_ball_flags(self) -> dict[str, bool]:
        return {
            "Poké Ball": bool(self.allow_poke_ball),
            "Great Ball": bool(self.allow_great_ball),
            "Ultra Ball": bool(self.allow_ultra_ball),
        }

    def enabled_balls_in_priority(self) -> list[str]:
        flags = self.allowed_ball_flags()
        ordered: list[str] = []
        for raw in (self.ball_priority or "").split(","):
            name = raw.strip()
            if not name:
                continue
            # Normalize common spellings to canonical names.
            key = name.casefold().replace("é", "e")
            if "ultra" in key:
                canon = "Ultra Ball"
            elif "great" in key:
                canon = "Great Ball"
            else:
                canon = "Poké Ball"
            if flags.get(canon) and canon not in ordered:
                ordered.append(canon)
        # Keep any enabled balls that were omitted from the priority string.
        for canon, enabled in flags.items():
            if enabled and canon not in ordered:
                ordered.append(canon)
        return ordered

    def point_for_ball(self, ball_name: str) -> Point:
        key = ball_name.casefold().replace("é", "e")
        if "ultra" in key:
            return self.ultraball_point
        if "great" in key:
            return self.greatball_point
        return self.pokeball_point

    def save(self) -> None:
        """Atomic save — backs up any calibrated config before overwriting.

        Retries on OneDrive/file locks (WinError 5) so hotkey spam can't brick the UI.
        """
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _backup_calibrated_config()
        payload = json.dumps(asdict(self), indent=2, ensure_ascii=False) + "\n"
        tmp = CONFIG_PATH.with_suffix(".json.tmp")
        last_err: Optional[Exception] = None
        for attempt in range(6):
            try:
                tmp.write_text(payload, encoding="utf-8")
                try:
                    tmp.replace(CONFIG_PATH)
                except OSError:
                    # OneDrive often locks the live file during rename — fall back.
                    CONFIG_PATH.write_text(payload, encoding="utf-8")
                    try:
                        tmp.unlink(missing_ok=True)
                    except TypeError:
                        if tmp.exists():
                            tmp.unlink()
                    except Exception:
                        pass
                if settings_dict_calibrated(asdict(self)):
                    try:
                        shutil.copy2(CONFIG_PATH, CONFIG_BAK_PATH)
                    except Exception:
                        pass
                return
            except OSError as e:
                last_err = e
                time.sleep(0.12 * (attempt + 1))
        if last_err is not None:
            app_log(f"Config save failed after retries: {last_err}")
            raise last_err

    @classmethod
    def load(cls) -> "Settings":
        """Load settings; auto-restore from .bak if live config was wiped."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        raw = _recover_calibrated_config()
        if raw is None:
            s = cls()
            # First run only — never clobber a mysterious existing file.
            if not CONFIG_PATH.exists():
                s.save()
            return s
        try:
            data = dict(raw)
            for key in (
                "battle_region", "name_region", "shiny_region", "hp_region",
                "message_region", "ball_name_region", "farm_region", "snipes_region",
                "pvp_opponent_region", "pvp_my_region",
            ):
                data[key] = Region(**data.get(key, {}) if isinstance(data.get(key), dict) else {})
            for key in (
                "fight_point", "run_point", "false_swipe_point", "bellsprout_ko_point",
                "items_point", "pokeball_point", "greatball_point", "ultraball_point",
                "snipes_click_point",
            ):
                data[key] = Point(**data.get(key, {}) if isinstance(data.get(key), dict) else {})
            known = set(cls.__dataclass_fields__.keys())
            filtered = {k: v for k, v in data.items() if k in known}
            return cls(**filtered)
        except Exception:
            # Do not wipe disk with blanks — return in-memory defaults only.
            return cls()


class Vision:
    def __init__(self) -> None:
        # Angle classifier is expensive and unused for upright game UI text.
        self.ocr = RapidOCR()
        self._sct = mss.mss()

    @staticmethod
    def primary_monitor(sct=None) -> dict:
        """Windows primary display only (never the all-monitors virtual screen).

        mss.monitors[0] = combined virtual desktop (all monitors) — do not use.
        Primary is the display whose origin is (0, 0) in virtual coords.
        """
        own = sct is None
        if own:
            sct = mss.mss()
        try:
            mons = sct.monitors[1:]  # skip virtual "all"
            if not mons:
                return {"left": 0, "top": 0, "width": 1920, "height": 1080}
            for mon in mons:
                if int(mon.get("left", 1)) == 0 and int(mon.get("top", 1)) == 0:
                    return {
                        "left": int(mon["left"]),
                        "top": int(mon["top"]),
                        "width": int(mon["width"]),
                        "height": int(mon["height"]),
                    }
            # Fallback: first enumerated display
            mon = mons[0]
            return {
                "left": int(mon["left"]),
                "top": int(mon["top"]),
                "width": int(mon["width"]),
                "height": int(mon["height"]),
            }
        finally:
            if own:
                sct.close()

    @staticmethod
    def virtual_desktop(sct=None) -> dict:
        """Full virtual desktop spanning all monitors (mss monitors[0])."""
        own = sct is None
        if own:
            sct = mss.mss()
        try:
            mon = sct.monitors[0]
            return {
                "left": int(mon["left"]),
                "top": int(mon["top"]),
                "width": int(mon["width"]),
                "height": int(mon["height"]),
            }
        finally:
            if own:
                sct.close()

    def screenshot(self, region: Optional[Region] = None) -> np.ndarray:
        if region is None:
            monitor = self.primary_monitor(self._sct)
        else:
            # Clip requested crop to primary so OCR never reads the other screen.
            primary = self.primary_monitor(self._sct)
            left = max(primary["left"], region.x)
            top = max(primary["top"], region.y)
            right = min(primary["left"] + primary["width"], region.x + region.w)
            bottom = min(primary["top"] + primary["height"], region.y + region.h)
            w = max(1, right - left)
            h = max(1, bottom - top)
            monitor = {"left": left, "top": top, "width": w, "height": h}
        img = np.array(self._sct.grab(monitor))
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

    def screenshot_anywhere(self, region: Region) -> np.ndarray:
        """Screenshot any absolute screen region (any monitor — no primary clip)."""
        monitor = {
            "left": int(region.x),
            "top": int(region.y),
            "width": max(1, int(region.w)),
            "height": max(1, int(region.h)),
        }
        img = np.array(self._sct.grab(monitor))
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

    @staticmethod
    def screenshot_once(region: Optional[Region] = None, *, any_monitor: bool = False) -> np.ndarray:
        with mss.mss() as sct:
            if region is not None and any_monitor:
                monitor = {
                    "left": int(region.x),
                    "top": int(region.y),
                    "width": max(1, int(region.w)),
                    "height": max(1, int(region.h)),
                }
            elif region is None and any_monitor:
                monitor = Vision.virtual_desktop(sct)
            elif region is None:
                monitor = Vision.primary_monitor(sct)
            else:
                primary = Vision.primary_monitor(sct)
                left = max(primary["left"], region.x)
                top = max(primary["top"], region.y)
                right = min(primary["left"] + primary["width"], region.x + region.w)
                bottom = min(primary["top"] + primary["height"], region.y + region.h)
                monitor = {
                    "left": left,
                    "top": top,
                    "width": max(1, right - left),
                    "height": max(1, bottom - top),
                }
            img = np.array(sct.grab(monitor))
            return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

    def _run_ocr(self, processed: np.ndarray, *, use_det: bool) -> str:
        result, _ = self.ocr(processed, use_det=use_det, use_cls=False)
        if not result:
            return ""
        return " ".join(str(row[1]) for row in result).strip()

    def _prep_fast(self, img: np.ndarray) -> np.ndarray:
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        big = cv2.resize(gray, None, fx=2.5, fy=2.5, interpolation=cv2.INTER_CUBIC)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        return clahe.apply(big)

    def _prep_name_hires(self, img: np.ndarray) -> np.ndarray:
        """Sharper upscale for tiny nameplate glyphs (accuracy > speed)."""
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        big = cv2.resize(gray, None, fx=3.0, fy=3.0, interpolation=cv2.INTER_CUBIC)
        clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8))
        return clahe.apply(big)

    def _prep_alt(self, img: np.ndarray) -> np.ndarray:
        gray = self._prep_fast(img)
        _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return th

    def _prep_inv(self, img: np.ndarray) -> np.ndarray:
        gray = self._prep_fast(img)
        _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        return th

    def read_text(self, region: Region, *, use_det: bool = True, retry: bool = False) -> str:
        if not region.valid():
            return ""
        img = self.screenshot(region)
        text = self._run_ocr(self._prep_fast(img), use_det=use_det)
        if text or not retry:
            return text
        return self._run_ocr(self._prep_alt(img), use_det=use_det)

    def read_text_anywhere(
        self, region: Region, *, use_det: bool = True, retry: bool = True
    ) -> str:
        """OCR on any monitor (used by Snipes on a 2nd display)."""
        if not region.valid():
            return ""
        img = self.screenshot_anywhere(region)
        text = self._run_ocr(self._prep_fast(img), use_det=use_det)
        if text or not retry:
            return text
        alt = self._run_ocr(self._prep_alt(img), use_det=use_det)
        if alt:
            return alt
        return self._run_ocr(self._prep_inv(img), use_det=use_det)

    def read_name_candidates(
        self, region: Region, *, quick: bool = False, slim: bool = False
    ) -> list[str]:
        """OCR nameplate with multi-prep consensus (same engine, different views).

        quick: 2–3 fast preps (battle react).
        slim: 2 preps first, escalate only if empty/disagree (confirm without the 5s tax).
        full (default): up to 4 preps + optional det — rare escalation path.
        """
        if not region.valid():
            return []

        def _ocr_crop(crop: Region) -> list[str]:
            img = self.screenshot(crop)
            counts: dict[str, int] = {}
            samples: dict[str, str] = {}

            def _add(text: str) -> None:
                key = text.casefold().strip()
                if not text or not key:
                    return
                counts[key] = counts.get(key, 0) + 1
                samples[key] = text

            def _agreed() -> bool:
                return bool(counts) and max(counts.values()) >= 2

            def _has_solid() -> bool:
                for key in counts:
                    compact = "".join(ch for ch in key if ch.isalnum())
                    if len(compact) >= 4:
                        return True
                return False

            if quick:
                _add(self._run_ocr(self._prep_name_hires(img), use_det=False))
                if not _has_solid():
                    _add(self._run_ocr(self._prep_alt(img), use_det=False))
                elif len(counts) != 1:
                    _add(self._run_ocr(self._prep_alt(img), use_det=False))
                if not _has_solid() or (counts and len(counts) > 1 and not _agreed()):
                    _add(self._run_ocr(self._prep_inv(img), use_det=False))
            elif slim:
                _add(self._run_ocr(self._prep_name_hires(img), use_det=False))
                _add(self._run_ocr(self._prep_alt(img), use_det=False))
                if not _has_solid() or (len(counts) > 1 and not _agreed()):
                    _add(self._run_ocr(self._prep_inv(img), use_det=False))
                if not counts:
                    _add(self._run_ocr(self._prep_name_hires(img), use_det=True))
            else:
                for processed in (
                    self._prep_name_hires(img),
                    self._prep_fast(img),
                    self._prep_alt(img),
                    self._prep_inv(img),
                ):
                    _add(self._run_ocr(processed, use_det=False))
                    if _agreed() and _has_solid():
                        break
                if not counts or max(counts.values()) < 2:
                    _add(self._run_ocr(self._prep_name_hires(img), use_det=True))

            ordered = sorted(counts.keys(), key=lambda k: (-counts[k], -len(k)))
            return [samples[k] for k in ordered]

        # Normal padded nameplate.
        pad_x, pad_y = 18, 8
        crop = Region(
            max(0, region.x - pad_x),
            max(0, region.y - pad_y),
            region.w + pad_x * 2,
            region.h + pad_y * 2,
        )
        found = _ocr_crop(crop)

        def _solid_enough(texts: list[str]) -> bool:
            for t in texts:
                if len("".join(ch for ch in t if ch.isalnum())) >= 3:
                    return True
            return False

        if found and _solid_enough(found):
            return found

        # Empty/junk read (Cherubi on-screen but tight box missed it) — wider HUD strip.
        # Includes area above the nameplate for "Wild Cherubi" style titles.
        wide = Region(
            max(0, region.x - 60),
            max(0, region.y - 90),
            region.w + 160,
            region.h + 120,
        )
        wide_found = _ocr_crop(wide)
        return wide_found or found

    def read_name_text(self, region: Region, *, quick: bool = False) -> str:
        cands = self.read_name_candidates(region, quick=quick)
        return cands[0] if cands else ""

    def quick_battle_probe(self, region: Region) -> bool:
        """Cheap screen check so we only OCR when the battle menu might be up."""
        if not region.valid():
            return False
        img = self.screenshot(region)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        light = float(np.mean(gray >= 165))
        dark = float(np.mean(gray <= 90))
        # Battle menus are usually panel+text (both light glyphs and darker panels).
        # Keep this strict enough that overworld grass/HUD doesn't always trip.
        return light >= 0.04 and dark >= 0.12

    def nameplate_busy(self, region: Region) -> bool:
        """True when the name crop looks like a wild nameplate (not empty overworld)."""
        if not region.valid():
            return False
        img = self.screenshot(region)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        # Nameplates usually have bright text on a darker/colored strip.
        light = float(np.mean(gray >= 180))
        contrast = float(gray.std())
        return light >= 0.04 and contrast >= 18.0

    @staticmethod
    def hp_ratio(region: Region) -> float:
        """Estimate remaining HP from a tight crop of the colored HP bar.

        Pokemon bars fill from the left. We count colored columns / width.
        Returns 1.0 only when the bar looks full — never as a 'missing calibration' fake.
        """
        if not region.valid():
            return -1.0  # signal: not calibrated / unusable
        img = Vision.screenshot_once(region)
        if img is None or img.size == 0:
            return -1.0
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)

        # Broader ranges so red/yellow/green bars still register across monitors/themes.
        green = cv2.inRange(hsv, np.array([30, 35, 35]), np.array([100, 255, 255]))
        yellow = cv2.inRange(hsv, np.array([12, 40, 40]), np.array([40, 255, 255]))
        red1 = cv2.inRange(hsv, np.array([0, 50, 40]), np.array([15, 255, 255]))
        red2 = cv2.inRange(hsv, np.array([165, 50, 40]), np.array([180, 255, 255]))
        # Some UIs use orange/pink-ish damage colors.
        orange = cv2.inRange(hsv, np.array([5, 80, 80]), np.array([25, 255, 255]))
        mask = green | yellow | red1 | red2 | orange

        # Prefer the middle slice of the crop (avoids bar borders / glass overlays).
        h = mask.shape[0]
        y0 = max(0, h // 4)
        y1 = min(h, h - h // 4)
        band = mask[y0:y1, :] if y1 > y0 else mask
        cols = np.count_nonzero(band, axis=0)
        thresh = max(1, int(band.shape[0] * 0.15))
        filled = np.count_nonzero(cols >= thresh)
        if filled == 0:
            # Fallback: any strong saturation pixels (colorful fill).
            sat = hsv[:, :, 1]
            val = hsv[:, :, 2]
            colorish = (sat > 50) & (val > 50)
            band2 = colorish[y0:y1, :] if y1 > y0 else colorish
            cols2 = np.count_nonzero(band2, axis=0)
            filled = np.count_nonzero(cols2 >= thresh)
            if filled == 0:
                return 0.0
        return min(1.0, float(filled) / max(1, region.w))

    @staticmethod
    def save(region: Region, name: str) -> Path:
        path = SHOT_DIR / f"{int(time.time())}_{name}.png"
        cv2.imwrite(str(path), Vision.screenshot_once(region if region.valid() else None))
        return path


class BotEngine:
    ARROW_KEYS = {
        "left": Key.left,
        "right": Key.right,
        "up": Key.up,
        "down": Key.down,
    }
    WASD_KEYS = {
        "left": "a",
        "right": "d",
        "up": "w",
        "down": "s",
    }

    def __init__(self, settings: Settings, event_queue: queue.Queue):
        self.settings = settings
        self.q = event_queue
        self.vision = Vision()
        self.kb = keyboard.Controller()
        self.mouse = mouse.Controller()
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.caught = 0
        self.shinies = 0
        self.encounters = 0
        self.fled = 0
        self.balls_thrown_total = 0
        self._last_battle_check = 0.0
        self._cached_in_battle = False
        self._catches_since_break = 0
        self._break_every = 10
        # Remaining farm path after a mid-walk battle (direction, steps, hold_sec).
        self._roam_plan: list[tuple[str, int, float]] = []
        # Signed hold-seconds from the Start position (right+/down+). Used to
        # hard-snap home when a farm area box is set — soft step caps alone drift.
        self._farm_dx = 0.0
        self._farm_dy = 0.0
        # Set by Snipes after Add me — farm loop re-clicks the game before walking.
        self._needs_game_focus = False
        self._walk_battle_tick = 0
        self._false_battle_streak = 0
        # After a false mid-walk probe, skip probes briefly so L/R isn't OCR-thrashed.
        self._probe_ignore_until = 0.0
        self._refresh_human_profile()

    def emit(self, kind: str, value) -> None:
        self.q.put((kind, value))

    def status(self, text: str) -> None:
        app_log(text)
        self.emit("status", text)

    def abort_with_error(self, reason: str) -> None:
        """Stop cleanly with a visible error and log entry."""
        msg = f"ERROR: {reason}"
        app_log(msg)
        self.status(msg)
        self.stop_event.set()
        self.emit("running", False)

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.pause_event.clear()
        self.caught = self.shinies = self.encounters = 0
        self.fled = 0
        self.balls_thrown_total = 0
        self._catches_since_break = 0
        self._break_every = random.randint(9, 12)
        self._roam_plan = []
        self._farm_dx = 0.0
        self._farm_dy = 0.0
        self._needs_game_focus = False
        self._walk_battle_tick = 0
        self._false_battle_streak = 0
        self._probe_ignore_until = 0.0
        self._refresh_human_profile()
        self._last_battle_check = 0.0
        self._cached_in_battle = False
        self.emit("caught", 0)
        self.emit("shinies", 0)
        self.emit("encounters", 0)
        self.emit("fled", 0)
        self.emit("balls", 0)
        app_log("=== Bot started ===")
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def pause(self) -> None:
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.status("Resumed")
        else:
            self.pause_event.set()
            self.status("Paused")

    def set_paused(self, paused: bool) -> None:
        """Non-toggle pause for Snipes (brief cursor steal)."""
        if paused:
            self.pause_event.set()
            # Drop any held movement key so it isn't stuck while focus is away.
            self._release_movement_keys()
        else:
            self.pause_event.clear()

    def _release_movement_keys(self) -> None:
        for key in ("left", "right", "up", "down"):
            try:
                self.kb.release(self._movement_key(key))
            except Exception:
                pass

    def game_focus_point(self) -> tuple[int, int] | None:
        """Best on-game pixel to click so fullscreen PRO regains keyboard focus."""
        for region in (
            self.settings.farm_region,
            self.settings.message_region,
            self.settings.battle_region,
            self.settings.name_region,
        ):
            if region.valid():
                return (
                    int(region.x + region.w / 2),
                    int(region.y + region.h / 2),
                )
        # Calibrated battle buttons live on the game monitor.
        for point in (
            self.settings.fight_point,
            self.settings.run_point,
            self.settings.items_point,
        ):
            if point.valid():
                return int(point.x), int(point.y)
        try:
            mon = Vision.primary_monitor()
            return (
                int(mon["left"] + mon["width"] / 2),
                int(mon["top"] + mon["height"] / 2),
            )
        except Exception:
            return None

    def ensure_game_focus(self, *, force: bool = False) -> None:
        """Activate + click the game so WASD / arrows land after Snipes steals focus."""
        if not force and not self._needs_game_focus:
            return
        self._needs_game_focus = False
        self.status("Re-clicking game to resume farming…")
        try:
            self.focus_game()
        except Exception:
            pass
        time.sleep(0.15)
        xy = self.game_focus_point()
        if xy is None:
            self.status("No game click point — calibrate farm/battle region")
            return
        fx, fy = xy
        try:
            # Two clicks — first brings window forward, second confirms focus.
            for i, (ox, oy) in enumerate(((0, 0), (2, -2))):
                self.mouse.position = (fx + ox, fy + oy)
                time.sleep(0.08)
                self.mouse.click(mouse.Button.left, 1)
                time.sleep(0.14 if i == 0 else 0.10)
            self.status(f"Game focused at ({fx}, {fy}) — farming")
        except Exception as exc:
            self.status(f"Game refocus click failed: {exc}")

    def stop(self) -> None:
        self.stop_event.set()
        self.pause_event.clear()
        self._needs_game_focus = False
        self.status("Stopped")
        self.emit("running", False)

    def focus_game(self) -> bool:
        """Optional focus helper. Fullscreen games often have no usable window title —
        an empty title (or a miss) must not abort farming."""
        title = self.settings.game_window_title.strip()
        if not title:
            return True
        matches = [w for w in gw.getWindowsWithTitle(title) if w.title]
        if not matches:
            return True
        try:
            w = matches[0]
            if w.isMinimized:
                w.restore()
            w.activate()
            time.sleep(0.35)
            return True
        except Exception:
            return True

    def humanize_on(self) -> bool:
        return bool(getattr(self.settings, "humanize_inputs", False))

    def _refresh_human_profile(self) -> None:
        """Battle click/timing personality — walk paths stay fixed."""
        self._click_pre = random.uniform(0.028, 0.090)
        self._click_dwell = random.uniform(0.022, 0.065)
        self._click_post = random.uniform(0.028, 0.085)
        # Micro-offset radius around the calibrated geo-lock point (pixels).
        self._click_radius = random.randint(3, 7)
        self._action_scale = random.uniform(0.90, 1.22)

    def human_sleep(
        self,
        base: float,
        spread: float = 0.28,
        *,
        max_delay: float | None = None,
    ) -> None:
        """Sleep with optional human-like jitter. Always respects stop."""
        delay = max(0.02, float(base))
        if self.humanize_on() and delay > 0.04:
            factor = 1.0 + random.uniform(-spread, spread)
            delay = max(0.03, delay * factor)
            if random.random() < 0.14:
                delay += random.uniform(0.05, 0.22)
        if max_delay is not None:
            delay = min(delay, max(0.0, float(max_delay)))
        if delay <= 0:
            return
        end = time.time() + delay
        while time.time() < end:
            if self.stop_event.is_set():
                return
            if self.pause_event.is_set():
                self._wait_if_paused()
                continue
            time.sleep(min(0.05, max(0.0, end - time.time())))

    def action_pause(self, extra: float = 0.0) -> None:
        """Pause around action_delay — scaled by current humanize profile."""
        base = float(self.settings.action_delay) + float(extra)
        if self.humanize_on():
            base *= self._action_scale
        self.human_sleep(base, spread=0.32 if self.humanize_on() else 0.0)

    def click_point(self, point: Point, label: str) -> bool:
        """Click a calibrated point. With Humanize: micro-offsets around that geo-lock."""
        if not point.valid():
            self.status(f"{label} click point is not calibrated")
            return False
        # Geo-lock: calibrated pixel is the anchor; humanize only jitters nearby.
        ax, ay = int(point.x), int(point.y)
        x, y = ax, ay
        if self.humanize_on():
            radius = max(2, min(8, int(getattr(self, "_click_radius", 5))))
            x = ax + random.randint(-radius, radius)
            y = ay + random.randint(-radius, radius)
            self.human_sleep(getattr(self, "_click_pre", 0.05), spread=0.25)
            cur = self.mouse.position
            mid_x = int((cur[0] + x) / 2) + random.randint(-2, 2)
            mid_y = int((cur[1] + y) / 2) + random.randint(-2, 2)
            self.mouse.position = (mid_x, mid_y)
            self.human_sleep(random.uniform(0.012, 0.040), spread=0.2)
        self.mouse.position = (x, y)
        if self.humanize_on():
            self.human_sleep(getattr(self, "_click_dwell", 0.05), spread=0.2)
        else:
            self.human_sleep(0.05)
        self.mouse.click(mouse.Button.left, 1)
        if self.humanize_on():
            self.human_sleep(getattr(self, "_click_post", 0.05), spread=0.25)
        return True

    def run(self) -> None:
        self.emit("running", True)
        self.focus_game()
        # Give you time to click into the fullscreen game so keys actually land there.
        for i in range(2, 0, -1):
            if self.stop_event.is_set():
                self.emit("running", False)
                self.status("Stopped")
                return
            self.status(f"Click the game now — moving in {i}…")
            time.sleep(1.0)

        self.status("Searching…")
        while not self.stop_event.is_set():
            self._wait_if_paused()
            if self.stop_event.is_set():
                break

            # After Snipes clicks Add me on another monitor, reclaim game focus
            # from THIS thread so walk keys actually land.
            self.ensure_game_focus()

            if self.caught >= self.settings.catch_goal:
                self.status("Catch goal reached")
                self.emit("alert", "Goal reached")
                break

            if self.walking_battle_check() or self.is_battle(force=False):
                self._false_battle_streak = 0
                self.handle_battle()
                # Wait until Fight UI is actually gone before walking again.
                self._wait_until_overworld()
                self.ensure_game_focus(force=True)
                # Resume whatever roam legs were left mid-cycle — do not restart.
                if self._roam_plan and not self.stop_event.is_set():
                    self.status("Battle over — resuming farm path")
                    self._execute_roam_plan()
                # Physics drift + mid-battle cuts — snap back inside the farm box.
                if (
                    self.farm_leash_on()
                    and not self._roam_plan
                    and not self.stop_event.is_set()
                ):
                    self._farm_snap_home()
            else:
                if self._roam_plan:
                    # Stuck "Battle mid-left / Resuming" loops from false probes.
                    if self._false_battle_streak >= 3:
                        self.status(
                            "False battle loop — clearing path and walking fresh"
                        )
                        self._roam_plan = []
                        self._cached_in_battle = False
                        self._false_battle_streak = 0
                        self.ensure_game_focus(force=True)
                        continue
                    self.status("Resuming farm path")
                    self._execute_roam_plan()
                else:
                    if self.farm_leash_on():
                        self._farm_snap_home()
                    if self._roam_plan:
                        # Snap home hit a battle mid-walk — finish that first.
                        continue
                    self.search_cycle()

        self.stop_event.set()
        self.emit("running", False)
        self.status("Stopped")

    def _wait_if_paused(self) -> None:
        while self.pause_event.is_set() and not self.stop_event.is_set():
            time.sleep(0.1)

    def _movement_key(self, direction: str):
        table = self.WASD_KEYS if self.settings.movement_keys == "WASD" else self.ARROW_KEYS
        return table[direction]

    def farm_leash_on(self) -> bool:
        """Hard farm fence when a farm area box is calibrated."""
        return self.settings.farm_region.valid()

    def _farm_note_move(self, direction: str, held: float) -> None:
        """Accumulate signed walk offset from the Start home tile (seconds held)."""
        if not self.farm_leash_on() or held <= 0:
            return
        if direction == "left":
            self._farm_dx -= held
        elif direction == "right":
            self._farm_dx += held
        elif direction == "up":
            self._farm_dy -= held
        elif direction == "down":
            self._farm_dy += held

    def _farm_snap_home(self) -> None:
        """Walk the inverse of tracked offset so we stay inside the farm box."""
        if not self.farm_leash_on() or self.stop_event.is_set():
            return
        if self.pause_event.is_set() or self.is_battle(force=False):
            return
        dx = self._farm_dx
        dy = self._farm_dy
        # Ignore tiny timing noise.
        if abs(dx) < 0.07:
            dx = 0.0
            self._farm_dx = 0.0
        if abs(dy) < 0.07:
            dy = 0.0
            self._farm_dy = 0.0
        if dx == 0.0 and dy == 0.0:
            return

        self.status(
            f"Farm leash — recentering "
            f"(Δx={self._farm_dx:+.2f}s Δy={self._farm_dy:+.2f}s)"
        )
        # Correct the larger axis first; exact holds (no humanize jitter).
        axes: list[tuple[str, float]] = []
        if abs(dx) >= abs(dy):
            if dx:
                axes.append(("left" if dx > 0 else "right", abs(dx)))
            if dy:
                axes.append(("up" if dy > 0 else "down", abs(dy)))
        else:
            if dy:
                axes.append(("up" if dy > 0 else "down", abs(dy)))
            if dx:
                axes.append(("left" if dx > 0 else "right", abs(dx)))

        for direction, dur in axes:
            if self.stop_event.is_set() or self.pause_event.is_set():
                return
            if self.is_battle(force=False):
                return
            # Estimate steps only for status text.
            step_unit = max(0.08, float(self.settings.step_hold) + float(self.settings.step_delay))
            steps = max(1, int(round(dur / step_unit)))
            rem = self.tap_steps(direction, steps, hold_seconds=dur)
            if rem < 0:
                return
            if rem > 0.04:
                # Battle mid-recenter — leftover stays in the offset via _farm_note_move.
                return

    def _farm_leash_cap(self, configured: int) -> int:
        """Cap one roam leg tightly so paired walks stay inside the farm box."""
        if configured <= 0:
            return 0
        if not self.farm_leash_on():
            return configured
        r = self.settings.farm_region
        # Conservative tile guess + margin — never roam far when leashed.
        tiles = max(2, min(int(r.w / 48), int(r.h / 48)))
        budget = max(1, min(3, max(1, tiles // 3)))
        return max(1, min(int(configured), budget))

    def _hold_seconds_for_steps(self, count: int) -> float:
        """Exact hold duration for a step count (smooth key-hold, not tap gaps)."""
        if count <= 0:
            return 0.0
        # Snappy continuous hold — ignore step_delay (old tap-gap leftover).
        base_hold = max(0.035, float(self.settings.step_hold))
        return float(count) * base_hold

    def tap_steps(
        self,
        direction: str,
        count: int,
        *,
        hold_seconds: float | None = None,
    ) -> float:
        """Hold the movement key smoothly (no tap-tap-tap).

        Returns remaining hold seconds:
          0.0  = finished the full hold
          >0   = interrupted by battle (resume this much later)
          -1.0 = stop/pause
        """
        if count <= 0:
            return 0.0
        key = self._movement_key(direction)
        leash = self.farm_leash_on()
        if hold_seconds is not None:
            total = max(0.035, float(hold_seconds))
        else:
            total = self._hold_seconds_for_steps(count)

        if self.pause_event.is_set():
            return total
        # Pre-press: probe only; OCR confirm if it trips.
        if self._walk_should_stop(quick=True):
            if self._confirm_battle_for_walk():
                return total
            self._cached_in_battle = False
        self.status(f"Holding {direction} ({count} steps ≈ {total:.2f}s)")
        self.kb.press(key)
        remaining = 0.0
        started = time.time()
        # Short L/R holds must not mid-poll — overworld often trips the cheap
        # probe and each false trip costs a full OCR (logs: 0.05s hold → 1–2s).
        mid_poll = total >= 0.22
        next_poll = started + 0.12
        try:
            end = started + total
            while time.time() < end:
                if self.stop_event.is_set():
                    remaining = -1.0
                    return -1.0
                if self.pause_event.is_set():
                    remaining = max(0.035, end - time.time())
                    return remaining
                now = time.time()
                if mid_poll and now >= next_poll:
                    next_poll = now + 0.12
                    if self._walk_should_stop(quick=True):
                        remaining = max(0.035, end - now)
                        self.status(
                            f"Battle probe — released {direction} "
                            f"({remaining:.2f}s left)"
                        )
                        return remaining
                time.sleep(0.01)
        finally:
            held = max(0.0, time.time() - started)
            if remaining > 0:
                held = max(0.0, total - remaining)
            elif remaining < 0:
                held = max(0.0, time.time() - started)
            else:
                held = total
            self._farm_note_move(direction, held)
            try:
                self.kb.release(key)
            except Exception:
                pass
            if remaining == 0.0 and not self._cached_in_battle:
                self.human_sleep(0.008 if leash else 0.012)
        return 0.0

    def _plan_append(self, direction: str, steps: int, hold_seconds: float | None = None) -> None:
        if steps <= 0:
            return
        hold = (
            float(hold_seconds)
            if hold_seconds is not None
            else self._hold_seconds_for_steps(steps)
        )
        self._roam_plan.append((direction, int(steps), max(0.035, hold)))

    def _plan_pair(self, outward: str, home: str, count: int) -> None:
        """Queue out + reverse with identical hold times."""
        if count <= 0:
            return
        dur = self._hold_seconds_for_steps(count)
        self._plan_append(outward, count, dur)
        self._plan_append(home, count, dur)

    def _execute_roam_plan(self) -> None:
        """Run queued farm legs; on battle, leave remaining legs for resume."""
        while self._roam_plan and not self.stop_event.is_set():
            if self._walk_should_stop(quick=True):
                if self._confirm_battle_for_walk():
                    self.status("Battle mid-roam — pausing walk path")
                    return
                self._cached_in_battle = False
            direction, steps, hold = self._roam_plan.pop(0)
            rem = self.tap_steps(direction, steps, hold_seconds=hold)
            if rem < 0:
                self._roam_plan.insert(0, (direction, steps, hold))
                return
            if rem > 0.03:
                # Probe tripped mid-leg — confirm before treating as real battle.
                if not self._confirm_battle_for_walk():
                    # False probe: finish the leftover immediately (no re-queue loop).
                    self._cached_in_battle = False
                    rem2 = self.tap_steps(direction, steps, hold_seconds=rem)
                    if rem2 < 0:
                        self._roam_plan.insert(0, (direction, steps, rem))
                        return
                    if rem2 > 0.03 and self._confirm_battle_for_walk():
                        frac = min(1.0, rem2 / hold) if hold > 0 else 1.0
                        steps_left = max(1, int(round(steps * frac))) if steps > 0 else 1
                        self._roam_plan.insert(0, (direction, steps_left, rem2))
                        self._false_battle_streak = (
                            getattr(self, "_false_battle_streak", 0) + 1
                        )
                        self.status(
                            f"Battle mid-{direction} — will resume "
                            f"({len(self._roam_plan)} leg(s) left)"
                        )
                        return
                    self._false_battle_streak = 0
                    continue
                frac = min(1.0, rem / hold) if hold > 0 else 1.0
                steps_left = max(1, int(round(steps * frac))) if steps > 0 else 1
                self._roam_plan.insert(0, (direction, steps_left, rem))
                self._false_battle_streak = getattr(self, "_false_battle_streak", 0) + 1
                self.status(
                    f"Battle mid-{direction} — will resume "
                    f"({len(self._roam_plan)} leg(s) left)"
                )
                return
            self._false_battle_streak = 0

    def search_cycle(self) -> None:
        targets = " / ".join(self.settings.catch_targets())
        leash = self.farm_leash_on()
        if leash:
            self.status(f"Farm leash locked — searching for {targets}")
        else:
            self.status(f"Searching for {targets}")
        mode = self.settings.movement_mode
        self._roam_plan = []

        # Fixed walk path only — no random L/R (humanize is battle-only).
        if mode in ("Horizontal", "Custom"):
            n_l = self._farm_leash_cap(self.settings.left_steps)
            n_r = self._farm_leash_cap(self.settings.right_steps)
            if leash and (n_l > 0 or n_r > 0):
                pair = min(n_l, n_r) if (n_l > 0 and n_r > 0) else max(n_l, n_r)
                self._plan_pair("left", "right", pair)
            else:
                if n_l > 0:
                    self._plan_append("left", n_l)
                if n_r > 0:
                    self._plan_append("right", n_r)

        if mode in ("Vertical", "Custom"):
            n_u = self._farm_leash_cap(self.settings.up_steps)
            n_d = self._farm_leash_cap(self.settings.down_steps)
            if leash and (n_u > 0 or n_d > 0):
                pair = min(n_u, n_d) if (n_u > 0 and n_d > 0) else max(n_u, n_d)
                self._plan_pair("up", "down", pair)
            else:
                if n_u > 0:
                    self._plan_append("up", n_u)
                if n_d > 0:
                    self._plan_append("down", n_d)

        self._execute_roam_plan()

    def _opposite_dir(self, direction: str) -> str:
        return {
            "up": "down",
            "down": "up",
            "left": "right",
            "right": "left",
        }.get(direction, direction)

    def _queue_home(self, direction: str, steps: int) -> None:
        """Legacy helper — append a return leg onto the roam plan."""
        if steps <= 0:
            return
        self._plan_append(direction, int(steps))

    def _apply_home_corrections(self) -> None:
        """Resume any leftover roam plan (name kept for older call sites)."""
        if self._roam_plan:
            self._execute_roam_plan()

    def _wander_then_home(self, direction: str, steps: int) -> None:
        """Step off the farm line briefly, then always reverse back."""
        if steps <= 0:
            return
        self._plan_pair(direction, self._opposite_dir(direction), steps)
        self._execute_roam_plan()

    def is_battle(self, force: bool = False) -> bool:
        now = time.time()
        # Ultra-short cache so movement stays snappy.
        if not force and (now - self._last_battle_check) < 0.25:
            return self._cached_in_battle

        probe = self.vision.quick_battle_probe(self.settings.battle_region)
        # Most overworld frames: skip OCR entirely.
        if not force and not probe:
            self._last_battle_check = now
            self._cached_in_battle = False
            return False

        self._last_battle_check = now
        text = self.vision.read_text(
            self.settings.battle_region, use_det=True, retry=False
        ).casefold()
        self._cached_in_battle = bool(
            text and self.settings.battle_text_hint.casefold() in text
        )
        return self._cached_in_battle

    def walking_battle_check(self) -> bool:
        """Between roam cycles — OCR only when the cheap probe hints Fight UI."""
        if not self._walk_should_stop(quick=True):
            return False
        return self._confirm_battle_for_walk()

    def _confirm_battle_for_walk(self) -> bool:
        """OCR-confirm Fight/Run menu (or nameplate). Never trust probe alone."""
        now = time.time()
        battle_r = self.settings.battle_region
        name_r = self.settings.name_region
        in_battle = False
        hint = (self.settings.battle_text_hint or "fight").casefold().strip() or "fight"
        if battle_r.valid():
            text = self.vision.read_text(
                battle_r, use_det=True, retry=False
            ).casefold()
            if text:
                compact = "".join(ch for ch in text if ch.isalnum())
                if hint in text or "".join(ch for ch in hint if ch.isalnum()) in compact:
                    in_battle = True
                elif any(
                    w in text
                    for w in ("fight", "run", "bag", "pokemon", "pokémon", "item")
                ):
                    in_battle = True

        if not in_battle and name_r.valid():
            # Only count nameplate if Fight menu probe also looks busy —
            # overworld HUD can look "busy" and caused false mid-left loops.
            if self.vision.quick_battle_probe(battle_r):
                raw = self.vision.read_name_text(name_r, quick=True)
                cleaned = self._clean_name(raw)
                if len(cleaned) >= 3:
                    species, score = self.pokemon_identity(cleaned)
                    if species and score >= 70:
                        in_battle = True

        self._last_battle_check = now
        self._cached_in_battle = in_battle
        if not in_battle:
            # Overworld often matches the cheap probe — cool down so the next
            # short L/R hold isn't interrupted into another OCR stall.
            self._probe_ignore_until = now + 0.45
        return in_battle

    def _wait_until_overworld(self, timeout: float = 1.0) -> None:
        """After a battle, wait until Fight UI disappears before walking."""
        deadline = time.time() + max(0.25, float(timeout))
        self._cached_in_battle = False
        while time.time() < deadline and not self.stop_event.is_set():
            if self.pause_event.is_set():
                self._wait_if_paused()
                continue
            # Cheap check first — avoid double OCR stall after every flee.
            if not self.is_battle(force=False):
                self._cached_in_battle = False
                time.sleep(0.04)
                return
            time.sleep(0.06)
        self._cached_in_battle = False

    def _walk_should_stop(self, *, quick: bool) -> bool:
        """Return True when a battle is (likely) up and walking must stop."""
        now = time.time()
        if self._cached_in_battle and (now - self._last_battle_check) < 0.08:
            return True
        if now < float(getattr(self, "_probe_ignore_until", 0.0) or 0.0):
            return False

        battle_r = self.settings.battle_region
        # Mid-hold / pre-press: probe only (fast). OCR is caller's job when needed.
        probe = self.vision.quick_battle_probe(battle_r)
        if not probe:
            self._last_battle_check = now
            self._cached_in_battle = False
            return False
        return True

    def read_name(self) -> str:
        return self._clean_name(self.vision.read_name_text(self.settings.name_region))

    @staticmethod
    def _clean_name(raw: str) -> str:
        cleaned = raw.replace("♀", "").replace("♂", "").replace("|", "I")
        # PRO puts "Shiny" in the same nameplate — strip it so species matching still works.
        cleaned = re.sub(r"\bshiny\b", " ", cleaned, flags=re.IGNORECASE)
        # Drop level tags OCR sometimes glues onto the name.
        cleaned = re.sub(r"\blv\.?\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\blevel\s*\d+\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\d+", " ", cleaned)
        kept = []
        for ch in cleaned:
            if ch.isalpha() or ch in (" ", "-", "'", "."):
                kept.append(ch)
        return re.sub(r"\s+", " ", "".join(kept)).strip()

    @staticmethod
    def _text_has_shiny(text: str, hint: str = "shiny") -> bool:
        if not text:
            return False
        h = (hint or "shiny").casefold().strip() or "shiny"
        return h in text.casefold()

    def pokemon_identity(self, raw_name: str) -> tuple[str, int]:
        """Map OCR text to the single best Pokédex species with a confidence score."""
        if not raw_name:
            return "", 0
        a = raw_name.casefold().strip()
        a_compact = _compact_alnum(raw_name)
        # Tiny / punctuation OCR ('.' / 'Mr' → Mr. Mime at ~90%) must never drive a flee.
        if len(a_compact) < 4:
            return "", 0

        exact = None
        for name in POKEMON:
            b = name.casefold()
            b_compact = _compact_alnum(name)
            if a == b or a_compact == b_compact:
                return name, 100
            # Avoid short-substring false IDs ("man" → random *man* species).
            if len(a_compact) >= 4 and (
                (b_compact in a_compact and len(b_compact) >= 4)
                or (
                    a_compact in b_compact
                    and len(a_compact) >= max(4, len(b_compact) - 1)
                )
            ):
                if _ocr_supports_species(raw_name, name):
                    exact = name

        if exact is not None:
            return exact, 96

        result = process.extractOne(raw_name, POKEMON, scorer=fuzz.WRatio)
        if not result:
            return "", 0
        name, wratio, _ = result
        # Reject Pokédex beauty-contest winners the OCR text does not support.
        if not _ocr_supports_species(raw_name, name):
            return "", 0
        confirm = int(max(
            fuzz.ratio(a, name.casefold()),
            fuzz.partial_ratio(a, name.casefold()),
            fuzz.token_set_ratio(a, name.casefold()),
        ))
        # Require both scorers to roughly agree before trusting the ID.
        confidence = int((wratio * 0.55) + (confirm * 0.45))
        if abs(wratio - confirm) > 25:
            confidence = int(min(wratio, confirm))
        # Short stems like "Magne" fuzzy to Magnemite — cap unless near-exact.
        if len(a_compact) < 6 and a_compact != _compact_alnum(name):
            confidence = min(confidence, 74)
        return name, confidence

    def score_against_name(self, raw_name: str, species: str) -> int:
        if not raw_name or not species:
            return 0
        a = raw_name.casefold().strip()
        b = species.casefold().strip()
        if a == b:
            return 100
        a_compact = "".join(ch for ch in a if ch.isalnum())
        b_compact = "".join(ch for ch in b if ch.isalnum())
        if a_compact and a_compact == b_compact:
            return 100
        # Prefix of the hunt target ("Magne" → Magnezone, "Zuba"/"Zub" → Zubat).
        if (
            a_compact
            and b_compact
            and len(a_compact) >= 3
            and b_compact.startswith(a_compact)
        ):
            return 93 if len(a_compact) >= 4 else 88
        # Containment only when lengths are close — "man" must not score like Mankey.
        if a_compact and b_compact:
            shorter, longer = (
                (a_compact, b_compact)
                if len(a_compact) <= len(b_compact)
                else (b_compact, a_compact)
            )
            if shorter in longer and len(shorter) >= max(4, int(len(longer) * 0.72)):
                return 92
        return int(max(
            fuzz.WRatio(a, b),
            fuzz.partial_ratio(a, b),
            fuzz.token_set_ratio(a, b),
            fuzz.ratio(a, b),
            fuzz.ratio(a_compact, b_compact) if a_compact and b_compact else 0,
        ))

    def decide_catch_for_target(self, raw_name: str, target: str) -> tuple[bool, str, int, str]:
        """Catch ONLY on a strong match to the hunt target — never soft 'maybe'.

        False catches waste balls; prefer fleeing trash over catching the wrong mon.
        Missing the hunt target (OCR line-mate / truncated name) is worse — protect that.
        """
        if not raw_name:
            return False, "", 0, "no text read"

        # Hard floor for throwing a ball (soft 58 path caused wrong catches).
        hard_min = max(78, int(self.settings.ocr_match_threshold))

        target_score = self.score_against_name(raw_name, target)
        species, confidence = self.pokemon_identity(raw_name)

        if species and species.casefold() == target.casefold() and confidence >= hard_min:
            return True, species, confidence, "identified target"

        # If the OCR letters already match the selected hunt target, CATCH.
        # Never let a wrong Pokédex guess override that (caused Runs from Zubat/Magnezone).
        if target_score >= hard_min:
            return True, target, max(target_score, confidence), "target text match"

        # Truncated / line-mate OCR of the hunt target (Magnezone → Magne / Magneton).
        if target_score >= 65 and (
            _same_evo_line(species or "", target)
            or (
                species
                and _same_evo_line(species, target)
                and confidence >= 70
            )
        ):
            return True, target, max(target_score, confidence), "evo-line near target"

        if target_score >= 65 and (not species or confidence < hard_min):
            return True, target, target_score, "target stem match"

        if species and species.casefold() != target.casefold() and confidence >= hard_min:
            # Hallucinated IDs (Mr. Mime from junk OCR) must not force a flee.
            if not _ocr_supports_species(raw_name, species):
                if target_score >= 55:
                    return True, target, target_score, "target over unsupported id"
                return False, species or raw_name, max(confidence, target_score), "unsupported id"
            if _same_evo_line(species, target) and target_score >= 55:
                return True, target, max(target_score, confidence), "evo-line protect"
            # Real different species (Natu while hunting Zubat) → flee, don't catch.
            return False, species, confidence, f"identified as {species}"

        return False, species or raw_name, max(confidence, target_score), "low confidence"

    def decide_catch(self, raw_name: str) -> tuple[bool, str, int, str]:
        """Catch when OCR matches any configured target."""
        targets = self.settings.catch_targets()
        if not targets:
            return False, "", 0, "no target set"
        if len(targets) == 1:
            return self.decide_catch_for_target(raw_name, targets[0])

        best_catch = None
        best_any = ("", False, "", 0, "no read")
        for target in targets:
            catch, name, score, reason = self.decide_catch_for_target(raw_name, target)
            row = (raw_name, catch, name, score, reason)
            if catch and (best_catch is None or score > best_catch[3]):
                best_catch = row
            if score > best_any[3]:
                best_any = row
        _, catch, name, score, reason = best_catch if best_catch is not None else best_any
        return catch, name, score, reason

    def read_name_for_target(
        self, *, quick: bool = False, slim: bool = False
    ) -> tuple[str, bool, str, int, str, str]:
        """Take OCR candidates; use the highest-confidence species ID.

        Returns (cleaned, catch, name, score, reason, nameplate_raw).
        nameplate_raw is uncleaned OCR (keeps 'Shiny' for shiny checks).

        quick=True: fast battle react (1–3 OCR).
        slim=True: confirm without the old 8–10 OCR tax (2–3 OCR, one pass).
        """
        best_catch = None
        best_flee = ("", False, "", 0, "no read")
        nameplate_raw = ""
        hard_min = max(78, int(self.settings.ocr_match_threshold))
        # One pass is enough when slim/quick; full mode may do a second only if weak.
        passes = 1 if (quick or slim) else 2

        for i in range(passes):
            candidates = self.vision.read_name_candidates(
                self.settings.name_region, quick=quick, slim=slim and not quick
            )
            if candidates:
                blob = " ".join(candidates)
                if blob:
                    nameplate_raw = blob
            if not candidates and i < passes - 1:
                time.sleep(0.03)
                continue
            for cand in candidates or [""]:
                cleaned = self._clean_name(cand)
                if not cleaned:
                    continue
                catch, name, score, reason = self.decide_catch(cleaned)
                row = (cleaned, catch, name, score, reason)
                if catch and (best_catch is None or score > best_catch[3]):
                    best_catch = row
                if score > best_flee[3]:
                    best_flee = row
                # Rock-solid hunt hit — stop burning OCR immediately.
                if catch and score >= 90:
                    return (*row, nameplate_raw)
            if best_catch is not None and best_catch[3] >= hard_min:
                return (*best_catch, nameplate_raw)
            # Clear supported trash ID — no need for a second expensive pass.
            if (
                best_flee[3] >= 88
                and str(best_flee[4]).startswith("identified as")
                and _ocr_supports_species(best_flee[0], best_flee[2])
            ):
                return (*best_flee, nameplate_raw)
            if i < passes - 1:
                time.sleep(0.03)

        chosen = best_catch if best_catch is not None else best_flee
        return (*chosen, nameplate_raw)

    def _target_resemblance(self, *texts: str) -> int:
        """Best fuzzy score of any OCR blob against any hunt target."""
        best = 0
        targets = self.settings.catch_targets()
        if not targets:
            return 0
        for text in texts:
            if not text:
                continue
            for target in targets:
                best = max(best, self.score_against_name(text, target))
        return int(best)

    def _selected_target_visible_in_hud(self) -> tuple[str, int, str] | None:
        """Last-chance: selected hunt name literally on the battle HUD.

        Used when the tight nameplate OCR returns '?' but Cherubi/etc is still
        on screen (nameplate + 'Wild Cherubi' title). Does NOT force-catch junk —
        only returns when a configured target name is clearly present.
        """
        targets = self.settings.catch_targets()
        name_r = self.settings.name_region
        if not targets or not name_r.valid():
            return None

        hard_min = max(78, int(self.settings.ocr_match_threshold))
        # Wide strip: nameplate + area above (VS Wild X title often sits higher).
        wide = Region(
            max(0, name_r.x - 80),
            max(0, name_r.y - 140),
            name_r.w + 220,
            name_r.h + 180,
        )
        blobs: list[str] = []
        for cand in self.vision.read_name_candidates(wide, slim=False):
            if cand:
                blobs.append(cand)
        hud = self.vision.read_text(wide, use_det=True, retry=True)
        if hud:
            blobs.append(hud)

        joined = " ".join(blobs)
        if not joined.strip():
            return None
        cleaned = self._clean_name(joined)
        compact_blob = _compact_alnum(joined)
        joined_cf = joined.casefold()

        # "Wild Cherubi" / "VS. Wild Cherubi"
        wild = re.search(
            r"\bwild\s+([a-zA-Z][a-zA-Z .']{1,24})", joined, flags=re.IGNORECASE
        )
        if wild:
            wild_name = self._clean_name(wild.group(1))
            for target in targets:
                if self.score_against_name(wild_name, target) >= hard_min:
                    return target, 96, "wild-title match"
                if _same_evo_line(wild_name, target):
                    return target, 92, "wild-title evo-line"

        for target in targets:
            t_cf = target.casefold().strip()
            t_c = _compact_alnum(target)
            if len(t_c) >= 4 and t_c in compact_blob:
                return target, 95, "selected name in HUD"
            if t_cf and t_cf in joined_cf:
                return target, 95, "selected name in HUD"
            score = self.score_against_name(cleaned or joined, target)
            if score >= hard_min:
                return target, score, "HUD target text match"
            # Truncated stem still clearly the hunt mon.
            if score >= 85 and (
                _same_evo_line(cleaned, target)
                or (t_c and compact_blob.startswith(t_c[: max(4, len(t_c) - 2)]))
            ):
                return target, score, "HUD target stem"
        return None

    def _confident_non_target(
        self, target_match: bool, best_name: str, score: int, reason: str, raw_name: str = ""
    ) -> bool:
        """True only when OCR clearly ID'd a different species — safe to flee fast."""
        if target_match:
            return False
        if score < 88:
            return False
        if not reason.startswith("identified as"):
            return False
        if not best_name:
            return False
        # Same evolution line as a hunt target (Magnezone vs Magneton) → reconfirm, don't flee.
        for target in self.settings.catch_targets():
            if _same_evo_line(best_name, target) or _same_evo_line(raw_name, target):
                return False
        # Garbage / hallucinated IDs ('.' / 'Mr' / lone 'Mime' → Mr. Mime) — not safe.
        if not _ocr_supports_species(raw_name, best_name):
            return False
        compact = _compact_alnum(raw_name)
        if len(compact) < 4:
            return False
        return True

    def shiny_detected(self, name_text: str = "", *, quick: bool = False) -> bool:
        """True if 'shiny' appears on the nameplate (PRO) or optional shiny region."""
        hint = self.settings.shiny_text_hint.casefold()
        if name_text and self._text_has_shiny(name_text, hint):
            return True
        if not name_text:
            name_ocr = self.vision.read_name_text(
                self.settings.name_region, quick=quick
            )
            if self._text_has_shiny(name_ocr, hint):
                return True
        if not quick and self.settings.shiny_region.valid():
            shiny_text = self.vision.read_text(
                self.settings.shiny_region, use_det=False, retry=False
            )
            if self._text_has_shiny(shiny_text, hint):
                return True
        return False

    def handle_battle(self) -> None:
        """Fast trash flee; careful confirms only when the name might be a hunt target."""
        self.encounters += 1
        self.emit("encounters", self.encounters)
        self.status("Battle detected")
        time.sleep(0.04)

        (
            raw_name,
            target_match,
            best_name,
            score,
            reason,
            nameplate,
        ) = self.read_name_for_target(quick=True)

        shiny = False
        if self.settings.catch_any_shiny:
            shiny = self.shiny_detected(nameplate or raw_name, quick=True)

        # --- Fast paths ---
        # Strong target on quick read → catch immediately (no second OCR wave).
        if shiny or (target_match and score >= 88):
            pass
        elif target_match and score >= 78 and not shiny:
            # Soft match — one slim confirm only (not the old full 8–10 OCR).
            self.status(f"Double-checking catch ID ({score}%)…")
            (
                raw_name,
                target_match,
                best_name,
                score,
                reason,
                nameplate2,
            ) = self.read_name_for_target(slim=True)
            if nameplate2:
                nameplate = nameplate2
        elif self._confident_non_target(
            target_match, best_name, score, reason, raw_name
        ) and self._target_resemblance(raw_name, best_name, nameplate) < 40:
            # Clearly some other species and NOT close to hunt target → Run now.
            self.emit(
                "detected",
                f"OCR '{raw_name or '?'}' → {best_name or 'unknown'} "
                f"({score}% / {reason}) — FLEE"
            )
            self.status(
                f"Not {' / '.join(self.settings.catch_targets())} "
                f"(saw {best_name or raw_name or 'unknown'}, {score}%) — Run"
            )
            self.flee_battle()
            return
        else:
            # Ambiguous — slim confirm (2–3 OCR), escalate only if still junk.
            self.status(
                f"Confirming name (quick saw '{raw_name or '?'}' / {score}%)…"
            )
            (
                raw_name,
                target_match,
                best_name,
                score,
                reason,
                nameplate2,
            ) = self.read_name_for_target(slim=True)
            if nameplate2:
                nameplate = nameplate2
            if self.settings.catch_any_shiny and not shiny:
                shiny = self.shiny_detected(nameplate or raw_name, quick=True)
            # Escalate to full OCR only when slim still looks empty/junk.
            if (
                not target_match
                and not shiny
                and not self._confident_non_target(
                    target_match, best_name, score, reason, raw_name
                )
                and len(_compact_alnum(raw_name or nameplate or "")) < 4
            ):
                (
                    raw_name,
                    target_match,
                    best_name,
                    score,
                    reason,
                    nameplate3,
                ) = self.read_name_for_target(slim=False)
                if nameplate3:
                    nameplate = nameplate3

        # Strict last gate — only a strong name match can force a catch.
        if not target_match and not shiny:
            blob = " ".join(x for x in (nameplate, raw_name, best_name) if x).strip()
            for target in self.settings.catch_targets():
                if blob and self.score_against_name(blob, target) >= 80:
                    target_match = True
                    best_name = target
                    score = max(score, self.score_against_name(blob, target))
                    reason = "target last-gate match"
                    break
                # Protect hunt target from OCR line-mate / truncated reads.
                if blob and self.score_against_name(blob, target) >= 70:
                    if _same_evo_line(best_name or "", target) or _same_evo_line(
                        raw_name or "", target
                    ):
                        target_match = True
                        best_name = target
                        score = max(score, self.score_against_name(blob, target))
                        reason = "evo-line last-gate protect"
                        break
                # Prefix stem of the target ("Magne" while hunting Magnezone).
                raw_c = _compact_alnum(raw_name)
                tgt_c = _compact_alnum(target)
                if raw_c and tgt_c and len(raw_c) >= 4 and tgt_c.startswith(raw_c):
                    target_match = True
                    best_name = target
                    score = max(score, 93)
                    reason = "target prefix protect"
                    break
                # Distinctive stems in the nameplate blob (zone/magne while hunting Magnezone).
                blob_c = _compact_alnum(blob)
                if tgt_c and blob_c and len(tgt_c) >= 6:
                    stem = tgt_c[:5]
                    tail = tgt_c[-4:]
                    if stem in blob_c or tail in blob_c:
                        target_match = True
                        best_name = target
                        score = max(score, 90)
                        reason = "target stem-in-blob protect"
                        break

        # Hallucinated ID (Mr. Mime from junk) — clear it; never treat as a real ID.
        if (
            not target_match
            and not shiny
            and best_name
            and reason.startswith("identified as")
            and not (
                _ocr_supports_species(raw_name, best_name)
                or _ocr_supports_species(nameplate, best_name)
            )
        ):
            best_name = raw_name or "unknown"
            reason = "unsupported id cleared"
            score = min(score, 50)

        # Strict: CATCH only on real target evidence. Never force-catch on junk.
        # Unsure → try one wide HUD pass for the selected name(s) before Run.
        safe_flee = self._confident_non_target(
            target_match, best_name, score, reason, raw_name
        )

        if not target_match and not shiny and not safe_flee:
            hud_hit = self._selected_target_visible_in_hud()
            if hud_hit is not None:
                best_name, score, reason = hud_hit
                target_match = True
                raw_name = raw_name or best_name
                self.status(
                    f"HUD found {best_name} — catching ({score}% / {reason})"
                )

        bellsprout_ko = (
            (not target_match)
            and (not shiny)
            and self.settings.ko_bellsprout_instead_of_flee
            and self._looks_like_bellsprout(best_name, raw_name)
        )
        trash_ko = (
            (not target_match)
            and (not shiny)
            and self.settings.ko_trash_instead_of_flee
        )

        if shiny or target_match:
            decision = "CATCH"
        elif trash_ko or bellsprout_ko:
            decision = "KO"
        else:
            decision = "FLEE"
            if not safe_flee and not reason.startswith("identified as"):
                reason = "unsure — Run"

        self.emit(
            "detected",
            f"OCR '{raw_name or '?'}' → {best_name or 'unknown'} "
            f"({score}% / {reason}) — {decision}"
        )

        if shiny:
            self.status(f"SHINY {best_name or raw_name or 'Pokémon'} found")
            Vision.save(self.settings.name_region, "shiny")
            self.capture(shiny=True)
        elif target_match:
            self.status(f"Matched {best_name} — catching ({score}%)")
            self.capture(shiny=False)
        elif trash_ko or bellsprout_ko:
            label = best_name or raw_name or "wild"
            if bellsprout_ko and not trash_ko:
                self.status("Bellsprout detected — can't flee, using KO move")
            else:
                self.status(f"KO mode — killing {label}")
            self.ko_wild(label)
        else:
            self.status(
                f"Not {' / '.join(self.settings.catch_targets())} "
                f"(saw {best_name or raw_name or 'unknown'}, {score}%) — Run"
            )
            self.flee_battle()

    def _looks_like_bellsprout(self, best_name: str, raw_name: str) -> bool:
        """True when OCR / species ID looks like Bellsprout (flee-trap encounters)."""
        for name in (best_name, raw_name):
            if not name:
                continue
            if "bellsprout" in name.casefold().replace(" ", ""):
                return True
            if self.score_against_name(name, "Bellsprout") >= max(
                70, int(self.settings.ocr_match_threshold) - 2
            ):
                return True
            species, conf = self.pokemon_identity(name)
            if (
                species
                and species.casefold() == "bellsprout"
                and conf >= max(70, int(self.settings.ocr_match_threshold) - 2)
            ):
                return True
        return False

    def ko_wild(self, label: str = "wild") -> None:
        """Fight + damaging move until the encounter ends (same point as Bellsprout KO)."""
        ko = self.settings.bellsprout_ko_point
        if not ko.valid():
            self.status("KO move not calibrated — clicking Run")
            self.flee_battle()
            return

        for attempt in range(1, 13):
            if self.stop_event.is_set():
                return
            if not self.is_battle(force=True):
                self.status(f"KO'd {label} — battle cleared")
                self._cached_in_battle = False
                return

            self.status(f"KOing {label} ({attempt}/12)")
            if not self.click_point(self.settings.fight_point, "Fight"):
                return
            self.human_sleep(self.settings.action_delay)
            if not self.click_point(ko, "KO move"):
                return
            self.human_sleep(self.settings.action_delay + 0.6)

        self.status(f"KO attempts done on {label} — continuing")
        self._cached_in_battle = False
        time.sleep(0.3)

    def ko_bellsprout(self) -> None:
        """Compat wrapper — Bellsprout flee-trap path."""
        self.ko_wild("Bellsprout")

    def flee_battle(self) -> None:
        """Flee by clicking the calibrated Run button only — never Escape."""
        for attempt in range(1, 7):
            if self.stop_event.is_set():
                return
            if not self.is_battle(force=True):
                self.status("Got away")
                self.fled += 1
                self.emit("fled", self.fled)
                self._cached_in_battle = False
                return

            self.status(f"Clicking Run ({attempt}/6)")
            if not self.click_point(self.settings.run_point, "Run"):
                self.status("Run click point missing — cannot flee")
                break
            self.human_sleep(
                max(0.10, self.settings.action_delay * 0.28)
                if not self.humanize_on()
                else random.uniform(0.10, 0.20),
                spread=0.15,
            )

        if not self.is_battle(force=True):
            self.fled += 1
            self.emit("fled", self.fled)
            self.status("Got away")
        else:
            self.status("Flee attempts done — continuing")
        self._cached_in_battle = False
        time.sleep(0.08)

    def capture(self, shiny: bool) -> None:
        if self.settings.use_false_swipe:
            if not self._false_swipe_phase():
                return
        else:
            self.status("False Swipe off — going straight to balls")

        max_attempts = max(1, int(self.settings.capture_retry_limit))
        balls_thrown = 0

        while not self.stop_event.is_set():
            if balls_thrown >= max_attempts:
                self.abort_with_error(
                    f"Catch retry limit reached ({max_attempts}) — stopping"
                )
                return

            # First throw: we're fresh in battle — don't sit 14s waiting for Fight OCR.
            # After a break-free, wait for Fight so we don't throw mid-shake.
            if balls_thrown > 0:
                if not self._wait_ready_to_throw(timeout=8.0):
                    if self._read_caught_message():
                        self._register_catch(shiny, balls_thrown)
                        return
                    if balls_thrown > 0 and not self.is_battle(force=True):
                        self.status("Battle ended after a throw — counting as catch")
                        self._register_catch(shiny, balls_thrown)
                        return
                    self.status("Battle ended — no catch message seen (not counting as catch)")
                    return
            elif not self.is_battle(force=True):
                self.status("Battle ended before first throw")
                return

            next_num = balls_thrown + 1
            self.status(f"Throwing ball — attempt {next_num}/{max_attempts}")
            threw = self._throw_approved_ball()
            if threw is None:
                # Hard stop (no balls) — still salvage a catch if UI says so.
                if self._read_caught_message() or (
                    balls_thrown > 0 and not self.is_battle(force=True)
                ):
                    self._register_catch(shiny, max(balls_thrown, 1))
                return
            if not threw:
                if self._read_caught_message():
                    self._register_catch(shiny, max(balls_thrown, 1))
                    return
                if balls_thrown > 0:
                    # Prior throw may still be resolving (false break + bag OCR miss).
                    self.status("Throw skipped — re-checking prior ball result…")
                    result = self._wait_catch_result(timeout=10.0)
                    if result == "caught" or self._read_caught_message():
                        self._register_catch(shiny, balls_thrown)
                        return
                    if not self.is_battle(force=True):
                        self._register_catch(shiny, balls_thrown)
                        return
                    if result == "broke_free":
                        continue
                return
            balls_thrown = next_num
            self.balls_thrown_total += 1
            self.emit("balls", self.balls_thrown_total)
            self.status(f"Ball {balls_thrown} in the air — waiting for catch result…")

            result = self._wait_catch_result(timeout=8.0)
            if result == "caught":
                self._register_catch(shiny, balls_thrown)
                return
            if result == "broke_free":
                # Guard against false broke-free while catch is still resolving.
                time.sleep(0.25)
                if self._read_caught_message():
                    self._register_catch(shiny, balls_thrown)
                    return
                if not self.is_battle(force=True):
                    self.status("Battle ended after break check — counting as catch")
                    self._register_catch(shiny, balls_thrown)
                    return
                self.status(
                    f"Pokémon broke free after ball {balls_thrown} — preparing next throw"
                )
                time.sleep(0.15)
                continue
            # timeout / unclear
            if self._read_caught_message():
                self._register_catch(shiny, balls_thrown)
                return
            if not self.is_battle(force=True):
                self.status("Battle ended after timeout — counting as catch")
                self._register_catch(shiny, balls_thrown)
                return
            if self._fight_menu_ready():
                self.status("Catch result unclear — Fight menu is back, trying again")
                continue
            self.status(
                "Catch result timed out and battle UI is gone — "
                "assuming catch animation finished without OCR confirm"
            )
            self._register_catch(shiny, balls_thrown)
            return

    def _register_catch(self, shiny: bool, balls_thrown: int) -> None:
        counts_toward_goal = (not shiny) or self.settings.shinies_count_toward_goal
        if counts_toward_goal:
            self.caught += 1
        if shiny:
            self.shinies += 1
        self.emit("caught", self.caught)
        self.emit("shinies", self.shinies)
        label = balls_thrown if balls_thrown > 0 else 1
        self.status(f"Pokémon caught after {label} ball(s)")
        self._cached_in_battle = False
        # Click through Gotcha / summary so we can walk again immediately.
        self._dismiss_post_catch_ui()

        if self.humanize_on():
            # New battle click/timing personality after each catch.
            self._refresh_human_profile()
            self.human_sleep(random.uniform(0.20, 0.55), spread=0.2)
        else:
            time.sleep(0.05)

    def _dismiss_post_catch_ui(self) -> None:
        """Advance Gotcha / catch summary screens so overworld control returns."""
        self.status("Clearing catch screens…")
        click_xy: tuple[int, int] | None = None
        for region in (
            self.settings.message_region,
            self.settings.battle_region,
            self.settings.name_region,
        ):
            if region.valid():
                click_xy = (
                    int(region.x + region.w / 2),
                    int(region.y + region.h / 2),
                )
                break
        if click_xy is None:
            try:
                mon = Vision.primary_monitor()
                click_xy = (
                    int(mon["left"] + mon["width"] / 2),
                    int(mon["top"] + mon["height"] * 0.62),
                )
            except Exception:
                return

        # Two quick clicks — no heavy OCR waits (that was the long post-catch sit).
        for _ in range(2):
            if self.stop_event.is_set():
                return
            try:
                self.mouse.position = click_xy
                time.sleep(0.03)
                self.mouse.click(mouse.Button.left, 1)
            except Exception:
                return
            time.sleep(0.08)
        self._cached_in_battle = False

    def _read_caught_message(self) -> bool:
        if not self.settings.message_region.valid():
            return False
        msg = self.vision.read_text(
            self.settings.message_region, use_det=True, retry=False
        ).casefold()
        if not msg:
            return False
        hint = (self.settings.caught_text_hint or "caught").casefold()
        markers = (
            hint,
            "caught",
            "gotcha",
            "was caught",
            "successfully caught",
            "captured",
        )
        return any(m and m in msg for m in markers)

    def _battle_menu_text(self, *, fast: bool = True) -> str:
        """Read battle menu region — fast path first, det only when empty."""
        if not self.settings.battle_region.valid():
            return ""
        text = self.vision.read_text(
            self.settings.battle_region, use_det=False, retry=False
        ).casefold()
        if text or fast:
            return text
        return self.vision.read_text(
            self.settings.battle_region, use_det=True, retry=False
        ).casefold()

    def _battle_menu_visible(self) -> bool:
        """True when Fight/Bag/Run style battle menu text is on screen."""
        if not self.settings.battle_region.valid():
            return self.is_battle(force=True)
        text = self._battle_menu_text(fast=False)
        if not text:
            return False
        hint = (self.settings.battle_text_hint or "fight").casefold()
        markers = (hint, "fight", "bag", "item", "run", "pokemon", "pokémon")
        return any(m in text for m in markers if m)

    def _fight_menu_ready(self) -> bool:
        """True only when the root Fight command is visible.

        Broader markers like 'pokemon'/'item' false-trigger during catch shakes
        and cause extra throws after a successful catch.
        """
        if not self.settings.battle_region.valid():
            return self.is_battle(force=True)
        text = self._battle_menu_text(fast=False)
        if not text:
            return False
        hint = (self.settings.battle_text_hint or "fight").casefold()
        return hint in text or "fight" in text

    def _wait_ready_to_throw(self, timeout: float = 10.0) -> bool:
        """Wait until Fight is back so we don't throw mid-shake."""
        deadline = time.time() + timeout
        stable = 0
        while time.time() < deadline and not self.stop_event.is_set():
            if self._read_caught_message():
                return False  # already caught — caller should confirm
            if self._fight_menu_ready():
                stable += 1
                if stable >= 1:
                    return True
            else:
                stable = 0
            time.sleep(0.08)
        return self._fight_menu_ready()

    def _wait_catch_result(self, timeout: float = 11.0) -> str:
        """Poll after a throw. Returns 'caught', 'broke_free', or 'timeout'.

        During PRO ball shakes the battle menu disappears — that is NOT
        'battle ended' and must not start another throw.

        Do NOT treat brief OCR flicker as Fight returning.
        After the shake floor, treat clear overworld / caught text as success
        immediately so we don't sit ~20s after a finished catch.
        """
        deadline = time.time() + timeout
        started = time.time()
        saw_menu_gone = False
        fight_stable = 0
        overworld_stable = 0
        # Floor so mid-shake isn't counted as a finished catch.
        min_break_wait = 2.6
        while time.time() < deadline and not self.stop_event.is_set():
            if self._read_caught_message():
                return "caught"

            fight = self._fight_menu_ready()
            elapsed = time.time() - started

            if not fight:
                saw_menu_gone = True
                fight_stable = 0
                if elapsed >= min_break_wait:
                    # Catch finished: Fight never came back and battle UI faded.
                    probe = False
                    if self.settings.battle_region.valid():
                        probe = self.vision.quick_battle_probe(
                            self.settings.battle_region
                        )
                    if not probe:
                        overworld_stable += 1
                        if overworld_stable >= 1:
                            return "caught"
                    else:
                        overworld_stable = 0
                        if self._read_caught_message():
                            return "caught"
            elif elapsed >= min_break_wait:
                overworld_stable = 0
                fight_stable += 1
                if fight_stable >= 2 and (saw_menu_gone or elapsed >= 5.0):
                    if self._read_caught_message():
                        return "caught"
                    return "broke_free"
            time.sleep(0.14)

        if self._read_caught_message():
            return "caught"
        # Timed out with no Fight — almost always a successful catch we failed to OCR.
        if saw_menu_gone and not self._fight_menu_ready():
            return "caught"
        if self._fight_menu_ready():
            return "broke_free"
        return "timeout"

    def _ensure_battle_root_menu(self, *, quick: bool = False) -> None:
        """Wait until Fight/Bag/Run root menu is visible — never press Escape."""
        hint = (self.settings.battle_text_hint or "fight").casefold()
        region = self.settings.battle_region
        attempts = 2 if quick else 4
        for attempt in range(1, attempts + 1):
            if self.stop_event.is_set() or not self.is_battle(force=True):
                return
            text = self._battle_menu_text(fast=(attempt == 1))
            root_markers = ("fight", "bag", "item", "run", "pokemon", "pokémon")
            if hint in text or any(m in text for m in root_markers):
                if "fight" in text or "bag" in text or "item" in text or hint in text:
                    return
            if quick:
                return
            self.status(f"Waiting for Fight/Bag menu ({attempt}/{attempts})…")
            time.sleep(0.06)
        self.status("Could not confirm Fight/Bag menu — trying Items anyway")

    def _false_swipe_phase(self) -> bool:
        """False Swipe a few times, then ALWAYS hand off to balls.

        Foolproof rules:
        1. Never exceed max_false_swipes (default 3).
        2. Stop early if HP clearly low.
        3. Stop early if HP does not drop after a swipe (bad OCR / wrong crop).
        4. Before Items, wait for Fight/Bag root menu (never Esc).
        """
        max_swipes = max(1, int(getattr(self.settings, "max_false_swipes", 3)))
        prev_ratio: Optional[float] = None

        for swipe_i in range(max_swipes):
            if self.stop_event.is_set():
                return False
            if not self.is_battle(force=True):
                return False

            self._ensure_battle_root_menu()
            self.status(f"False Swipe {swipe_i + 1}/{max_swipes}")
            if not self.click_point(self.settings.fight_point, "Fight"):
                self.abort_with_error("Fight click failed")
                return False
            self.human_sleep(self.settings.action_delay)
            if not self.click_point(self.settings.false_swipe_point, "False Swipe"):
                self.abort_with_error("False Swipe click failed")
                return False
            # Wait for attack animation + return to root menu.
            self.human_sleep(self.settings.action_delay + 0.5)

            ratio = self.vision.hp_ratio(self.settings.hp_region)
            if ratio < 0:
                self.status("HP bar unreadable — switching to balls after this swipe")
                self.emit("hp", 0.0)
                break

            self.emit("hp", ratio)
            self.status(f"HP reading {ratio * 100:.0f}% after False Swipe {swipe_i + 1}")

            if ratio < self.settings.hp_low_threshold:
                self.status(
                    f"HP below {self.settings.hp_low_threshold * 100:.0f}% — switching to balls"
                )
                break

            # If the bar didn't drop, more False Swipes won't help (and may keep "attacking").
            if prev_ratio is not None and ratio >= (prev_ratio - 0.03):
                self.status(
                    "HP did not drop after False Swipe — switching to balls "
                    "(recalibrate HP bar if this happens often)"
                )
                break
            prev_ratio = ratio

            if swipe_i + 1 >= max_swipes:
                self.status(f"Reached max False Swipes ({max_swipes}) — switching to balls")
                break

        self._ensure_battle_root_menu()
        self.status("False Swipe phase done — opening Items for Poké Ball")
        return True

    def _bag_text(self) -> str:
        region = self.settings.ball_name_region
        if region.valid():
            # Fast verify — det=True was adding multi-second stalls before every throw.
            return self.vision.read_text(region, use_det=False, retry=False).casefold()
        return ""

    def _ball_name_in_text(self, ball_name: str, bag_text: str) -> bool:
        if not bag_text:
            return False
        aliases = BALL_ALIASES.get(ball_name, (ball_name.casefold(),))
        normalized = bag_text.replace("é", "e")
        for alias in aliases:
            a = alias.casefold().replace("é", "e")
            if a in normalized or a.replace(" ", "") in normalized.replace(" ", ""):
                return True
            if fuzz.partial_ratio(a, normalized) >= max(78, int(self.settings.ocr_match_threshold)):
                return True
        return False

    def _throw_approved_ball(self) -> Optional[bool]:
        """Open Items, optionally OCR-verify an approved ball, then click it.

        Returns:
            True  — threw an approved ball
            False — click/open failed (caller should exit capture)
            None  — no approved ball available; automation already stopped
        """
        approved = self.settings.enabled_balls_in_priority()
        if not approved:
            self.abort_with_error("No approved Poké Balls available.")
            return None

        # If catch already resolved, do not open bag / throw again.
        if self._read_caught_message():
            return False

        # Fresh throw — click Items immediately. Re-throws after break-free confirm menu.
        self._ensure_battle_root_menu(quick=True)

        if not self.click_point(self.settings.items_point, "Items"):
            self.abort_with_error("Items menu click failed")
            return False
        self.human_sleep(0.16)

        # Single approved + calibrated → throw immediately (no bag OCR tax).
        if len(approved) == 1:
            ball_name = approved[0]
            point = self.settings.point_for_ball(ball_name)
            if not point.valid():
                self.abort_with_error(f"{ball_name} enabled but not calibrated")
                return None
            self.status(f"Throwing {ball_name}")
            if not self.click_point(point, ball_name):
                self.abort_with_error(f"{ball_name} click failed")
                return False
            return True

        bag_text = self._bag_text()
        if not bag_text:
            bag_text = self._bag_text()  # one quick retry after bag opens
        # If Items click landed wrong (still in Fight/moves), retry Items once.
        if not bag_text or not any(
            a.replace(" ", "") in bag_text.replace("é", "e").replace(" ", "")
            for ball in approved
            for a in BALL_ALIASES.get(ball, (ball.casefold(),))
        ):
            battle_txt = self._battle_menu_text(fast=True)
            if "fight" in battle_txt or "false" in battle_txt or not bag_text:
                self.status("Bag not open — retrying Items")
                self._ensure_battle_root_menu(quick=True)
                if self._read_caught_message():
                    return False
                if not self.click_point(self.settings.items_point, "Items"):
                    self.abort_with_error("Items menu click failed (retry)")
                    return False
                self.human_sleep(0.18)
                bag_text = self._bag_text()

        for ball_name in approved:
            point = self.settings.point_for_ball(ball_name)
            if not point.valid():
                self.status(f"{ball_name} enabled but not calibrated — skipping")
                continue

            if not self.settings.ball_name_region.valid():
                self.abort_with_error(
                    "Ball name region not calibrated — cannot verify ball type"
                )
                return None
            if not bag_text:
                bag_text = self._bag_text()
            if not self._ball_name_in_text(ball_name, bag_text):
                self.status(
                    f"Bag OCR does not show '{ball_name}' — trying next approved ball"
                )
                continue
            self.status(f"OCR confirmed '{ball_name}' in bag — throwing")

            if not self.click_point(point, ball_name):
                self.abort_with_error(f"{ball_name} click failed")
                return False
            return True

        # Soft fail: bag OCR often misses during post-catch / mid-animation UI.
        time.sleep(0.2)
        if self._read_caught_message() or not self.is_battle(force=True):
            self.status("Bag OCR miss after catch UI change — not stopping farm")
            return False
        if not self._fight_menu_ready():
            self.status("Bag OCR miss mid-animation — waiting (not hard-stopping)")
            return False

        if self.settings.stop_when_ball_unavailable:
            self.abort_with_error("No approved Poké Balls available.")
            return None

        self.status(
            "Bag OCR did not match any enabled ball — backing out (not hard-stopping)"
        )
        self._ensure_battle_root_menu()
        return False

    def wait_for_battle_end(self) -> None:
        deadline = time.time() + self.settings.battle_timeout
        while time.time() < deadline and not self.stop_event.is_set():
            if not self.is_battle(force=True):
                return
            time.sleep(0.35)


class RegionPicker(ctk.CTkToplevel):
    def __init__(self, parent, callback, *, any_monitor: bool = False):
        super().__init__(parent)
        self.callback = callback
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.82)
        self.configure(fg_color="black")
        self.start_x = self.start_y = 0
        self.rect = None

        if any_monitor:
            self.monitor = Vision.virtual_desktop()
            img = Vision.screenshot_once(any_monitor=True)
            banner = "ANY MONITOR — drag the needed area (incl. 2nd screen). Esc to cancel."
        else:
            # Primary monitor only — never span / capture both displays.
            self.monitor = Vision.primary_monitor()
            img = Vision.screenshot_once()
            banner = "PRIMARY MONITOR — drag the needed area. Esc to cancel."
        self.geometry(
            f"{self.monitor['width']}x{self.monitor['height']}"
            f"+{self.monitor['left']}+{self.monitor['top']}"
        )
        self.overrideredirect(True)

        img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        # Fit image exactly to monitor pixel size for 1:1 click mapping
        pil = Image.fromarray(img)
        if pil.size != (self.monitor["width"], self.monitor["height"]):
            pil = pil.resize(
                (self.monitor["width"], self.monitor["height"]),
                Image.Resampling.BILINEAR,
            )
        self.bg_image = ImageTk.PhotoImage(pil)

        import tkinter as tk
        self.canvas = tk.Canvas(
            self,
            cursor="cross",
            highlightthickness=0,
            width=self.monitor["width"],
            height=self.monitor["height"],
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_image(0, 0, image=self.bg_image, anchor="nw")
        self.canvas.create_text(
            30, 30, anchor="nw",
            text=banner,
            fill="white", font=("Segoe UI", 18, "bold")
        )
        self.canvas.bind("<ButtonPress-1>", self.on_down)
        self.canvas.bind("<B1-Motion>", self.on_move)
        self.canvas.bind("<ButtonRelease-1>", self.on_up)
        self.bind("<Escape>", lambda e: self.destroy())
        self.focus_force()

    def on_down(self, e):
        self.start_x, self.start_y = e.x, e.y
        self.rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="#A855F7", width=3)

    def on_move(self, e):
        if self.rect:
            self.canvas.coords(self.rect, self.start_x, self.start_y, e.x, e.y)

    def on_up(self, e):
        x1, y1 = min(self.start_x, e.x), min(self.start_y, e.y)
        x2, y2 = max(self.start_x, e.x), max(self.start_y, e.y)
        # Absolute virtual-desktop coords (primary origin is usually 0,0)
        abs_x = self.monitor["left"] + x1
        abs_y = self.monitor["top"] + y1
        self.callback(Region(abs_x, abs_y, max(1, x2 - x1), max(1, y2 - y1)))
        self.destroy()


class PointPicker(ctk.CTkToplevel):
    def __init__(self, parent, callback, label: str, *, any_monitor: bool = False):
        super().__init__(parent)
        self.callback = callback
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.84)
        self.configure(fg_color="black")

        if any_monitor:
            self.monitor = Vision.virtual_desktop()
            img = Vision.screenshot_once(any_monitor=True)
            banner = f"ANY MONITOR — click center of: {label}. Esc to cancel."
        else:
            self.monitor = Vision.primary_monitor()
            img = Vision.screenshot_once()
            banner = f"PRIMARY MONITOR — click center of: {label}. Esc to cancel."
        self.geometry(
            f"{self.monitor['width']}x{self.monitor['height']}"
            f"+{self.monitor['left']}+{self.monitor['top']}"
        )
        self.overrideredirect(True)

        img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        pil = Image.fromarray(img)
        if pil.size != (self.monitor["width"], self.monitor["height"]):
            pil = pil.resize(
                (self.monitor["width"], self.monitor["height"]),
                Image.Resampling.BILINEAR,
            )
        self.bg_image = ImageTk.PhotoImage(pil)

        import tkinter as tk
        self.canvas = tk.Canvas(
            self,
            cursor="crosshair",
            highlightthickness=0,
            width=self.monitor["width"],
            height=self.monitor["height"],
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_image(0, 0, image=self.bg_image, anchor="nw")
        self.canvas.create_text(
            30, 30, anchor="nw",
            text=banner,
            fill="white", font=("Segoe UI", 18, "bold")
        )
        self.canvas.bind("<Button-1>", self.on_click)
        self.bind("<Escape>", lambda e: self.destroy())
        self.focus_force()

    def on_click(self, e):
        abs_x = self.monitor["left"] + e.x
        abs_y = self.monitor["top"] + e.y
        self.callback(Point(abs_x, abs_y))
        self.destroy()


class SnipeWatcher:
    """Watches a screen box (any monitor) for 'add me' and clicks once per popup."""

    def __init__(self, settings: Settings, bot: BotEngine, q: queue.Queue):
        self.settings = settings
        self.bot = bot
        self.q = q
        self.vision = Vision()
        self.mouse = mouse.Controller()
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self._clicked_this_popup = False
        self.entries = 0

    def emit(self, kind: str, value) -> None:
        self.q.put((kind, value))

    def status(self, text: str) -> None:
        app_log(f"[Snipes] {text}")
        self.emit("snipes", text)

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self._clicked_this_popup = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        self.status("Watcher started")

    def stop(self) -> None:
        self.stop_event.set()
        self.status("Watcher stopped")

    def _farming_active(self) -> bool:
        return bool(
            self.bot.thread
            and self.bot.thread.is_alive()
            and not self.bot.stop_event.is_set()
        )

    def _hint_visible(self, text: str) -> bool:
        if not text:
            return False
        t = text.casefold()
        compact = "".join(ch for ch in t if ch.isalnum())
        hint = (self.settings.snipes_text_hint or "add me").casefold().strip()
        hint_compact = "".join(ch for ch in hint if ch.isalnum())
        if hint and hint in t:
            return True
        if hint_compact and hint_compact in compact:
            return True
        # Common OCR variants for the entry button
        return "addme" in compact

    def _refocus_game(self) -> None:
        """After clicking Add me on another monitor, put focus back on PRO."""
        # Prefer the bot's shared focus path (farm_region / battle UI / etc.).
        self.bot._needs_game_focus = True
        self.bot.ensure_game_focus(force=True)

    def _click_add_me(self) -> bool:
        point = self.settings.snipes_click_point
        if not point.valid():
            self.status("Add me click point not calibrated")
            return False
        farming = self._farming_active()
        if farming:
            self.bot.set_paused(True)
            self.status("Pausing farm — clicking Add me")
            time.sleep(0.25)
        try:
            self.mouse.position = (int(point.x), int(point.y))
            time.sleep(0.06)
            self.mouse.click(mouse.Button.left, 1)
            time.sleep(0.12)
            self.entries += 1
            self.emit("snipes_entries", self.entries)
            self.status(f"Clicked Add me (#{self.entries})")
            # Click back onto the game so farm keys land again.
            self._refocus_game()
            return True
        finally:
            if farming:
                # Mark again so the farm thread also re-clicks after unpause
                # (covers cases where this thread's click didn't stick).
                self.bot._needs_game_focus = True
                time.sleep(0.25)
                self.bot.set_paused(False)
                self.status("Farm resumed after snipe — reclaiming game focus")

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                region = self.settings.snipes_region
                if not region.valid():
                    time.sleep(1.0)
                    continue
                text = self.vision.read_text_anywhere(region, use_det=True, retry=True)
                visible = self._hint_visible(text)
                if visible:
                    if not self._clicked_this_popup:
                        if self._click_add_me():
                            self._clicked_this_popup = True
                            # Cooldown while the same popup stays up (~2 min).
                            cool = max(5.0, float(self.settings.snipes_cooldown_sec))
                            deadline = time.time() + cool
                            while time.time() < deadline and not self.stop_event.is_set():
                                time.sleep(0.25)
                else:
                    self._clicked_this_popup = False
                poll = max(0.6, float(self.settings.snipes_poll_sec))
                time.sleep(poll)
            except Exception as exc:
                self.status(f"Watcher error: {exc}")
                time.sleep(1.5)


class SearchablePokemon(ctk.CTkFrame):
    def __init__(self, parent, variable: ctk.StringVar):
        super().__init__(parent, fg_color="transparent")
        self.variable = variable
        self.search_var = ctk.StringVar(value=variable.get())
        self.entry = ctk.CTkEntry(
            self, textvariable=self.search_var,
            placeholder_text="Type a Pokémon name...",
            fg_color=COLORS["glass"], border_color=COLORS["purple"],
            height=40, corner_radius=10
        )
        self.entry.pack(fill="x")
        self.entry.bind("<KeyRelease>", self.refresh)
        self.list_frame = ctk.CTkScrollableFrame(self, height=130, fg_color=COLORS["panel2"], corner_radius=10)
        self.list_frame.pack(fill="x", pady=(6, 0))
        self.refresh()

    def refresh(self, _=None):
        for w in self.list_frame.winfo_children():
            w.destroy()
        q = self.search_var.get().strip()
        if not q:
            matches = POKEMON[:25]
        else:
            starts = [p for p in POKEMON if p.casefold().startswith(q.casefold())]
            contains = [p for p in POKEMON if q.casefold() in p.casefold() and p not in starts]
            matches = (starts + contains)[:40]
        for name in matches:
            b = ctk.CTkButton(
                self.list_frame, text=name, anchor="w",
                fg_color="transparent", hover_color=COLORS["purple3"],
                command=lambda n=name: self.select(n)
            )
            b.pack(fill="x", pady=1)

    def select(self, name: str):
        self.variable.set(name)
        self.search_var.set(name)
        self.refresh()


class MatrixRainBackground:
    """Gengar + Matrix rain on a canvas behind the mod menu UI.

    Streams scramble letters from "GOTTA CATCH EM ALL", and columns
    randomly lock in to spell those words as they fall.
    """

    PHRASE = "GOTTA CATCH EM ALL"
    WORDS = ("GOTTA", "CATCH", "EM", "ALL", "GOTTA CATCH EM ALL")

    def __init__(self, parent: tk.Misc):
        self._parent = parent
        self._alive = False
        self._job: Optional[str] = None
        self._cols: list[dict] = []
        self._layout_w = 0
        self._layout_h = 0
        self._font_main = ("Consolas", 12, "bold")
        self._font_head = ("Consolas", 13, "bold")
        letters = [c for c in self.PHRASE if c != " "]
        self._pool = list(dict.fromkeys(letters + [c.lower() for c in letters]))

        self.canvas = tk.Canvas(
            parent, bg=COLORS["bg"], highlightthickness=0, bd=0
        )
        self.canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self._lower_canvas()
        parent.bind("<Configure>", self._on_resize, add="+")

    def _lower_canvas(self) -> None:
        try:
            self._parent.tk.call("lower", self.canvas._w)
        except tk.TclError:
            pass

    def lower(self) -> None:
        self._lower_canvas()

    def start(self) -> None:
        if self._alive:
            return
        self._alive = True
        try:
            self._parent.update_idletasks()
            self._rebuild_columns()
            self.lower()
            self._tick()
        except Exception as e:
            print(f"Matrix rain start failed: {e}")
            self.shutdown()

    def _on_resize(self, event=None) -> None:
        if event is not None and event.widget is not self._parent:
            return
        self.lower()
        try:
            w = max(int(self._parent.winfo_width()), 1)
            h = max(int(self._parent.winfo_height()), 1)
        except tk.TclError:
            return
        if abs(w - self._layout_w) > 40 or abs(h - self._layout_h) > 40:
            self._layout_w = w
            self._layout_h = h
            self._rebuild_columns()

    def _rebuild_columns(self) -> None:
        try:
            w = max(int(self._parent.winfo_width()), 200)
            h = max(int(self._parent.winfo_height()), 200)
        except tk.TclError:
            return
        gap = 30
        count = min(28, max(6, w // gap))
        self._cols = []
        self._layout_w = w
        self._layout_h = h
        for i in range(count):
            if random.random() < 0.30:
                continue
            self._cols.append(self._new_column(i * gap + 6, h, cold_start=True))

    def _new_column(self, x: float, view_h: int, cold_start: bool = False) -> dict:
        trail = random.randint(4, 8)
        spell = random.choice(self.WORDS) if random.random() < 0.25 else None
        return {
            "x": x,
            "y": random.uniform(-view_h, view_h * 0.15) if cold_start else -random.randint(40, 220),
            "speed": random.uniform(2.4, 5.2),
            "trail": trail,
            "chars": [self._rand_char() for _ in range(trail)],
            "spell": spell,
            "spell_i": 0,
            "next_spell_in": random.randint(40, 140),
        }

    def _rand_char(self) -> str:
        return random.choice(self._pool)

    def _next_char(self, col: dict) -> str:
        spell = col.get("spell")
        if spell:
            while col["spell_i"] < len(spell) and spell[col["spell_i"]] == " ":
                col["spell_i"] += 1
            if col["spell_i"] < len(spell):
                ch = spell[col["spell_i"]]
                col["spell_i"] += 1
                if random.random() < 0.45:
                    ch = ch.lower()
                return ch
            col["spell"] = None
            col["spell_i"] = 0
            col["next_spell_in"] = random.randint(50, 160)
        col["next_spell_in"] = int(col.get("next_spell_in", 0)) - 1
        if col["next_spell_in"] <= 0 and random.random() < 0.5:
            col["spell"] = random.choice(self.WORDS)
            col["spell_i"] = 0
            col["next_spell_in"] = random.randint(70, 180)
        if random.random() < 0.12:
            return random.choice(random.choice(("GOT", "TAC", "CAT", "ALL", "EM", "CHA")))
        return self._rand_char()

    def _tick(self) -> None:
        if not self._alive:
            return
        try:
            if not self._parent.winfo_exists():
                return
            self.lower()
            h = max(int(self._parent.winfo_height()), 100)
            w = max(int(self._parent.winfo_width()), 100)
            if w > 100 and (not self._cols or abs(self._layout_w - w) > 100):
                self._rebuild_columns()

            self.canvas.delete("rain")
            for col in self._cols:
                col["y"] += col["speed"]
                col["chars"].insert(0, self._next_char(col))
                if len(col["chars"]) > col["trail"]:
                    col["chars"].pop()

                if col["y"] - col["trail"] * 15 > h + 20:
                    fresh = self._new_column(col["x"], h, cold_start=False)
                    col.clear()
                    col.update(fresh)

                spelling = col.get("spell") is not None
                for i, ch in enumerate(col["chars"]):
                    yy = col["y"] - i * 15
                    if yy < -20 or yy > h + 20:
                        continue
                    xx = col["x"]
                    if i == 0:
                        color = COLORS["matrix_head"]
                        font = self._font_head
                        self.canvas.create_oval(
                            xx - 3, yy - 2, xx + 15, yy + 16,
                            fill=COLORS["matrix_glow_soft"], outline="", tags="rain",
                        )
                        self.canvas.create_text(
                            xx, yy, text=ch, fill=COLORS["matrix_glow"],
                            font=self._font_head, anchor="nw", tags="rain",
                        )
                    elif spelling and i < 5:
                        color = COLORS["matrix_word"]
                        font = self._font_main
                        self.canvas.create_oval(
                            xx - 1, yy, xx + 12, yy + 13,
                            fill=COLORS["matrix_glow_soft"], outline="", tags="rain",
                        )
                    elif i < 2:
                        color = COLORS["matrix"]
                        font = self._font_main
                        self.canvas.create_oval(
                            xx + 1, yy + 2, xx + 10, yy + 12,
                            fill=COLORS["matrix_glow_soft"], outline="", tags="rain",
                        )
                    else:
                        color = COLORS["matrix_dim"]
                        font = self._font_main

                    self.canvas.create_text(
                        xx, yy, text=ch, fill=color,
                        font=font, anchor="nw", tags="rain",
                    )
        except Exception as e:
            print(f"Matrix rain tick error: {e}")

        if self._alive:
            self._job = self._parent.after(70, self._tick)

    def shutdown(self) -> None:
        self._alive = False
        if self._job is not None:
            try:
                self._parent.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        try:
            self.canvas.destroy()
        except Exception:
            pass


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.geometry("1040x820")
        self.minsize(960, 740)
        self.configure(fg_color=COLORS["bg"])
        icon = _resource_path("assets", "app.ico")
        if icon.exists():
            try:
                self.iconbitmap(default=str(icon))
            except Exception:
                try:
                    self.iconbitmap(str(icon))
                except Exception:
                    pass
        self.settings = Settings.load()
        self.q = queue.Queue()
        self.bot = BotEngine(self.settings, self.q)
        self.snipes = SnipeWatcher(self.settings, self.bot, self.q)
        self.regions = {}
        self._hotkey_listener = None
        self._overlay = None
        self._overlay_label = None
        self._sniping = False
        self._pvp_on = False
        self._hotkey_last: dict[str, float] = {}
        self._pvp_overlay = PvpOverlay(self)
        self._pvp_scanner: Optional[PvpScanner] = None
        self._matrix_rain: Optional[MatrixRainBackground] = None
        self._pulse_job = None
        self.update_status_var = ctk.StringVar(value="Checking GitHub for updates...")
        self._matrix_rain = MatrixRainBackground(self)
        self._build()
        self._matrix_rain.lower()
        self._setup_hotkeys()
        self.after(100, self.poll_events)
        self.after(1200, self.check_for_update)
        self.after(400, self._start_matrix_rain)
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def _start_matrix_rain(self) -> None:
        if self._matrix_rain is None:
            return
        try:
            self.update_idletasks()
            self._matrix_rain.start()
        except Exception as e:
            print(f"Matrix rain failed to start: {e}")

    def _stop_matrix_rain(self) -> None:
        rain = self._matrix_rain
        self._matrix_rain = None
        if rain is not None:
            try:
                rain.shutdown()
            except Exception:
                pass

    def glass_frame(self, parent):
        return ctk.CTkFrame(
            parent, fg_color=COLORS["panel"], border_color=COLORS["purple3"],
            border_width=1, corner_radius=18
        )

    def _load_gengar_header(self) -> Optional[ctk.CTkImage]:
        """Fractal Gengar with transparent bg so it blends into the UI."""
        path = _resource_path("assets", "gengar_header.png")
        if not path.exists():
            return None
        try:
            img = Image.open(path).convert("RGBA")
            arr = np.asarray(img).copy()
            # Force near-black to alpha (even if an older opaque PNG is bundled).
            lum = arr[:, :, :3].max(axis=2)
            soft = np.clip((lum.astype(np.float32) - 12.0) * (255.0 / 28.0), 0, 255).astype(np.uint8)
            arr[:, :, 3] = np.minimum(arr[:, :, 3], soft)
            img = Image.fromarray(arr, "RGBA")

            alpha = np.asarray(img)[:, :, 3]
            ys, xs = np.where(alpha > 20)
            if len(ys) > 0:
                pad = 10
                y0 = max(int(ys.min()) - pad, 0)
                y1 = min(int(ys.max()) + pad, img.height)
                x0 = max(int(xs.min()) - pad, 0)
                x1 = min(int(xs.max()) + pad, img.width)
                img = img.crop((x0, y0, x1, y1))
            h = 132
            w = max(1, int(img.width * h / img.height))
            return ctk.CTkImage(light_image=img, dark_image=img, size=(w, h))
        except Exception as e:
            print(f"Gengar header load failed: {e}")
            return None

    def _build(self):
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=24, pady=(14, 8))

        titles = ctk.CTkFrame(header, fg_color="transparent")
        titles.pack(side="left", fill="both", expand=True)
        ctk.CTkLabel(
            titles, text="WHISKEY MIKE'S", text_color=COLORS["purple"],
            font=ctk.CTkFont(size=29, weight="bold")
        ).pack(anchor="w")
        ctk.CTkLabel(
            titles, text="FARMIN TRAP", text_color=COLORS["text"],
            font=ctk.CTkFont(size=21, weight="bold")
        ).pack(anchor="w")
        ctk.CTkLabel(
            titles, text="Offline farming • F6 Farm • F7 Snipes • F8 PvP Helper • F12 Stop farm",
            text_color=COLORS["muted"]
        ).pack(anchor="w", pady=(2, 0))

        # Pack — never place() — so Gengar cannot overlap LIVE STATUS / tabs.
        right_head = ctk.CTkFrame(header, fg_color="transparent")
        right_head.pack(side="right", padx=(12, 0))

        self._running = False
        self._pulse_on = False
        self.run_indicator = ctk.CTkFrame(
            right_head, fg_color=COLORS["panel2"], corner_radius=12,
            border_width=1, border_color=COLORS["muted"]
        )
        self.run_indicator.pack(side="right", anchor="n", pady=(8, 0))
        self.run_dot = ctk.CTkLabel(
            self.run_indicator, text="●", text_color=COLORS["muted"],
            font=ctk.CTkFont(size=14)
        )
        self.run_dot.pack(side="left", padx=(12, 4), pady=8)
        self.run_label = ctk.CTkLabel(
            self.run_indicator, text="IDLE", text_color=COLORS["muted"],
            font=ctk.CTkFont(size=13, weight="bold")
        )
        self.run_label.pack(side="left", padx=(0, 14), pady=8)

        gengar_img = self._load_gengar_header()
        self._gengar_header = gengar_img
        if gengar_img is not None:
            self._gengar_label = ctk.CTkLabel(
                right_head, image=gengar_img, text="", fg_color="transparent"
            )
            self._gengar_label.pack(side="right", padx=(0, 10))
        else:
            self._gengar_label = None

        self.update_banner = ctk.CTkFrame(
            self,
            fg_color=COLORS["panel2"],
            border_color=COLORS["purple3"],
            border_width=1,
            corner_radius=12,
        )
        self.update_banner.pack(fill="x", padx=24, pady=(0, 10))
        ctk.CTkLabel(
            self.update_banner,
            text="UPDATES",
            text_color=COLORS["purple"],
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="left", padx=(14, 8), pady=8)
        ctk.CTkLabel(
            self.update_banner,
            textvariable=self.update_status_var,
            text_color=COLORS["text"],
            wraplength=760,
            justify="left",
        ).pack(side="left", fill="x", expand=True, pady=8)
        ctk.CTkButton(
            self.update_banner,
            text="CHECK",
            width=82,
            height=28,
            fg_color=COLORS["purple3"],
            hover_color=COLORS["purple2"],
            command=self.check_for_update,
        ).pack(side="right", padx=12, pady=8)

        tabs = ctk.CTkTabview(
            self, fg_color=COLORS["panel"], segmented_button_selected_color=COLORS["purple"],
            segmented_button_selected_hover_color=COLORS["purple2"]
        )
        tabs.pack(fill="both", expand=True, padx=24, pady=(0, 20))
        farm = tabs.add("Farm")
        calibrate = tabs.add("Calibration")
        controls = tabs.add("Controls")
        snipes = tabs.add("Snipes")
        pvp = tabs.add("PvP Helper")
        stats = tabs.add("Stats")

        self._build_farm(farm)
        self._build_calibration(calibrate)
        self._build_controls(controls)
        self._build_snipes(snipes)
        self._build_pvp(pvp)
        self._build_stats(stats)
        if self._matrix_rain is not None:
            self._matrix_rain.lower()

    def _build_farm(self, parent):
        page = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            scrollbar_button_color=COLORS["purple3"],
            scrollbar_button_hover_color=COLORS["purple2"],
        )
        page.pack(fill="both", expand=True)

        content = ctk.CTkFrame(page, fg_color="transparent")
        content.pack(fill="both", expand=True)

        left = self.glass_frame(content)
        right = self.glass_frame(content)
        # Fixed-width status column so it never collapses / gets covered.
        right.configure(width=320)
        right.pack_propagate(False)
        right.pack(side="right", fill="y", padx=(5, 8), pady=8)
        left.pack(side="left", fill="both", expand=True, padx=(8, 5), pady=8)

        self.target_var = ctk.StringVar(value=self.settings.target_pokemon)
        ctk.CTkLabel(left, text="TARGET POKÉMON 1", text_color=COLORS["purple"], font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=18, pady=(16, 6))
        self.search_widget = SearchablePokemon(left, self.target_var)
        self.search_widget.pack(fill="x", padx=18)

        self.target2_var = ctk.StringVar(value=getattr(self.settings, "target_pokemon_2", ""))
        ctk.CTkLabel(
            left,
            text="TARGET POKÉMON 2 (OPTIONAL)",
            text_color=COLORS["purple"],
            font=ctk.CTkFont(weight="bold"),
        ).pack(anchor="w", padx=18, pady=(14, 6))
        self.search_widget2 = SearchablePokemon(left, self.target2_var)
        self.search_widget2.pack(fill="x", padx=18)
        ctk.CTkButton(
            left,
            text="CLEAR TARGET 2",
            fg_color=COLORS["panel2"],
            hover_color=COLORS["danger"],
            command=lambda: self.target2_var.set(""),
        ).pack(anchor="w", padx=18, pady=(6, 0))

        row = ctk.CTkFrame(left, fg_color="transparent")
        row.pack(fill="x", padx=18, pady=14)
        self.goal_var = ctk.StringVar(value=str(self.settings.catch_goal))
        self.mode_var = ctk.StringVar(value=self.settings.movement_mode)
        self.keys_var = ctk.StringVar(value=getattr(self.settings, "movement_keys", "Arrows"))
        self._field(row, "Catch goal", self.goal_var, 0)
        self._combo(row, "Movement", self.mode_var, ["Horizontal", "Vertical", "Custom"], 1)
        self._combo(row, "Move keys", self.keys_var, ["Arrows", "WASD"], 2)

        steps = ctk.CTkFrame(left, fg_color="transparent")
        steps.pack(fill="x", padx=18)
        self.left_var = ctk.StringVar(value=str(self.settings.left_steps))
        self.right_var = ctk.StringVar(value=str(self.settings.right_steps))
        self.up_var = ctk.StringVar(value=str(self.settings.up_steps))
        self.down_var = ctk.StringVar(value=str(self.settings.down_steps))
        for i, (label, var) in enumerate([
            ("Left steps (walk length)", self.left_var), ("Right steps (walk length)", self.right_var),
            ("Up steps", self.up_var), ("Down steps", self.down_var)
        ]):
            self._field(steps, label, var, i)

        toggles = ctk.CTkFrame(left, fg_color="transparent")
        toggles.pack(fill="x", padx=18, pady=15)
        self.shiny_var = ctk.BooleanVar(value=self.settings.catch_any_shiny)
        self.shiny_goal_var = ctk.BooleanVar(value=self.settings.shinies_count_toward_goal)
        self.ko_bellsprout_var = ctk.BooleanVar(
            value=bool(getattr(self.settings, "ko_bellsprout_instead_of_flee", False))
        )
        self.ko_trash_var = ctk.BooleanVar(
            value=bool(getattr(self.settings, "ko_trash_instead_of_flee", False))
        )
        self.use_false_swipe_var = ctk.BooleanVar(
            value=bool(getattr(self.settings, "use_false_swipe", True))
        )
        self.humanize_var = ctk.BooleanVar(
            value=bool(getattr(self.settings, "humanize_inputs", False))
        )
        self.allow_poke_var = ctk.BooleanVar(value=bool(getattr(self.settings, "allow_poke_ball", True)))
        self.allow_great_var = ctk.BooleanVar(value=bool(getattr(self.settings, "allow_great_ball", False)))
        self.allow_ultra_var = ctk.BooleanVar(value=bool(getattr(self.settings, "allow_ultra_ball", False)))
        self.stop_ball_var = ctk.BooleanVar(
            value=bool(getattr(self.settings, "stop_when_ball_unavailable", True))
        )
        self.ball_priority_var = ctk.StringVar(
            value=getattr(self.settings, "ball_priority", "Poké Ball,Great Ball,Ultra Ball")
        )

        ctk.CTkSwitch(toggles, text="Catch any shiny Pokémon", variable=self.shiny_var, progress_color=COLORS["purple"]).pack(anchor="w", pady=5)
        ctk.CTkSwitch(toggles, text="Shinies count toward catch goal", variable=self.shiny_goal_var, progress_color=COLORS["purple"]).pack(anchor="w", pady=5)
        ctk.CTkSwitch(
            toggles,
            text="Use False Swipe (off = go straight to balls)",
            variable=self.use_false_swipe_var,
            progress_color=COLORS["purple"],
        ).pack(anchor="w", pady=5)
        self.max_fs_var = ctk.StringVar(
            value=str(getattr(self.settings, "max_false_swipes", 3))
        )
        fs_row = ctk.CTkFrame(toggles, fg_color="transparent")
        fs_row.pack(fill="x", pady=(0, 6))
        ctk.CTkLabel(
            fs_row,
            text="Max False Swipes (then always throw ball)",
            text_color=COLORS["muted"],
        ).pack(side="left")
        ctk.CTkEntry(fs_row, textvariable=self.max_fs_var, width=60, height=28).pack(
            side="right"
        )
        ctk.CTkSwitch(
            toggles,
            text="Humanize (battle only: timing jitter + micro-offset clicks around calibrated points)",
            variable=self.humanize_var,
            progress_color=COLORS["purple"],
        ).pack(anchor="w", pady=5)
        ctk.CTkSwitch(
            toggles,
            text="KO Bellsprout (can't flee) — uses calibrated KO move, not False Swipe",
            variable=self.ko_bellsprout_var,
            progress_color=COLORS["purple"],
        ).pack(anchor="w", pady=5)
        ctk.CTkSwitch(
            toggles,
            text="KO trash / keep killing — Fight + KO move instead of Run (still catches targets + shinies)",
            variable=self.ko_trash_var,
            progress_color=COLORS["purple"],
        ).pack(anchor="w", pady=5)

        ctk.CTkLabel(
            toggles,
            text="APPROVED BALLS (priority order below)",
            text_color=COLORS["purple"],
            font=ctk.CTkFont(weight="bold"),
        ).pack(anchor="w", pady=(12, 4))
        ctk.CTkSwitch(toggles, text="Allow Poké Ball", variable=self.allow_poke_var, progress_color=COLORS["purple"]).pack(anchor="w", pady=3)
        ctk.CTkSwitch(toggles, text="Allow Great Ball", variable=self.allow_great_var, progress_color=COLORS["purple"]).pack(anchor="w", pady=3)
        ctk.CTkSwitch(toggles, text="Allow Ultra Ball", variable=self.allow_ultra_var, progress_color=COLORS["purple"]).pack(anchor="w", pady=3)
        ctk.CTkSwitch(
            toggles,
            text="Stop when selected/approved ball is unavailable",
            variable=self.stop_ball_var,
            progress_color=COLORS["purple"],
        ).pack(anchor="w", pady=3)
        ctk.CTkLabel(toggles, text="Ball priority (comma-separated)", text_color=COLORS["muted"]).pack(anchor="w", pady=(8, 2))
        ctk.CTkEntry(toggles, textvariable=self.ball_priority_var, height=32).pack(fill="x", pady=(0, 4))
        ctk.CTkLabel(
            toggles,
            text="Example: Poké Ball,Great Ball,Ultra Ball",
            text_color=COLORS["muted"],
            font=ctk.CTkFont(size=11),
        ).pack(anchor="w")

        buttons = ctk.CTkFrame(left, fg_color="transparent")
        buttons.pack(fill="x", padx=18, pady=(5, 18))
        self.start_btn = ctk.CTkButton(
            buttons, text="START FARMING (F6)", fg_color=COLORS["purple"],
            hover_color=COLORS["purple2"], height=44, command=self.start_bot
        )
        self.start_btn.pack(side="left", fill="x", expand=True, padx=(0, 5))
        ctk.CTkButton(
            buttons, text="PAUSE", fg_color=COLORS["panel2"],
            border_color=COLORS["purple"], border_width=1, command=self.bot.pause
        ).pack(side="left", padx=5)
        ctk.CTkButton(
            buttons, text="STOP (F12)", fg_color=COLORS["panel2"],
            border_color=COLORS["danger"], border_width=1, command=self.stop_bot
        ).pack(side="left", padx=(5, 0))

        ctk.CTkLabel(right, text="LIVE STATUS", text_color=COLORS["purple"], font=ctk.CTkFont(weight="bold")).pack(anchor="w", padx=16, pady=(16, 8))
        self.status_var = ctk.StringVar(value="Stopped — press F6 to start")
        self.detected_var = ctk.StringVar(value="No encounter read yet")
        self.caught_var = ctk.StringVar(value="0")
        self.shinies_var = ctk.StringVar(value="0")
        self.encounters_var = ctk.StringVar(value="0")
        self.hp_var = ctk.StringVar(value="—")

        # Prominent activity strip so you can tell the bot is alive
        self.activity_strip = ctk.CTkFrame(
            right, fg_color=COLORS["panel2"], corner_radius=10,
            border_width=1, border_color=COLORS["muted"]
        )
        self.activity_strip.pack(fill="x", padx=14, pady=(0, 8))
        self.activity_var = ctk.StringVar(value="Bot is idle")
        ctk.CTkLabel(
            self.activity_strip, textvariable=self.activity_var,
            text_color=COLORS["muted"], font=ctk.CTkFont(size=13, weight="bold")
        ).pack(anchor="w", padx=12, pady=12)

        for label, var in [
            ("Status", self.status_var), ("Detected", self.detected_var),
            ("Caught", self.caught_var), ("Shinies", self.shinies_var),
            ("Encounters", self.encounters_var), ("HP estimate", self.hp_var)
        ]:
            box = ctk.CTkFrame(right, fg_color=COLORS["panel2"], corner_radius=10)
            box.pack(fill="x", padx=14, pady=5)
            ctk.CTkLabel(box, text=label, text_color=COLORS["muted"], font=ctk.CTkFont(size=11)).pack(anchor="w", padx=10, pady=(7, 0))
            ctk.CTkLabel(box, textvariable=var, text_color=COLORS["text"], wraplength=280).pack(anchor="w", padx=10, pady=(0, 7))

    def _build_calibration(self, parent):
        page = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            scrollbar_button_color=COLORS["purple3"],
            scrollbar_button_hover_color=COLORS["purple2"],
        )
        page.pack(fill="both", expand=True)

        wrap = self.glass_frame(page)
        wrap.pack(fill="both", expand=True, padx=8, pady=8)
        ctk.CTkLabel(wrap, text="SCREEN CALIBRATION", text_color=COLORS["purple"], font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w", padx=18, pady=(16, 4))
        ctk.CTkLabel(
            wrap,
            text="Open the game and enter a battle. Use each Select button to drag around that exact screen area. "
                 "Farm area is optional — when set, walk stays hard-leashed to the Start tile (auto-recenter).",
            text_color=COLORS["muted"]
        ).pack(anchor="w", padx=18, pady=(0, 12))

        self.region_labels = {}
        region_defs = [
            ("farm_region", "Farm area (optional)", "Draw around your grass patch — Start standing in the center. Bot tracks walk offset and recenters after battles. CLEAR disables."),
            ("battle_region", "Battle menu", "Area containing the Fight/Bag/Run text"),
            ("name_region", "Opponent name", "Area containing the wild Pokémon name"),
            ("shiny_region", "Shiny marker (optional)", "Only if SHINY is outside the name box — PRO usually has it in the name"),
            ("hp_region", "Opponent HP bar", "Tight crop around the colored HP bar (only if False Swipe is on)"),
            ("message_region", "Battle message", "Area showing caught/escaped messages"),
            ("ball_name_region", "Bag ball name(s)", "After opening Items — crop showing ball name text to verify type"),
        ]
        for key, title, desc in region_defs:
            row = ctk.CTkFrame(wrap, fg_color=COLORS["panel2"], corner_radius=10)
            row.pack(fill="x", padx=18, pady=5)
            text = ctk.CTkFrame(row, fg_color="transparent")
            text.pack(side="left", fill="x", expand=True, padx=12, pady=8)
            ctk.CTkLabel(text, text=title, text_color=COLORS["text"], font=ctk.CTkFont(weight="bold")).pack(anchor="w")
            ctk.CTkLabel(text, text=desc, text_color=COLORS["muted"]).pack(anchor="w")
            region = getattr(self.settings, key)
            var = ctk.StringVar(value=f"{region.x}, {region.y}, {region.w}, {region.h}")
            self.region_labels[key] = var
            ctk.CTkLabel(row, textvariable=var, text_color=COLORS["purple"]).pack(side="left", padx=10)
            btns = ctk.CTkFrame(row, fg_color="transparent")
            btns.pack(side="right", padx=8)
            if key == "farm_region":
                ctk.CTkButton(
                    btns, text="CLEAR", width=70, fg_color=COLORS["panel"],
                    hover_color=COLORS["purple3"],
                    command=lambda k=key: self.clear_region(k),
                ).pack(side="left", padx=4)
            ctk.CTkButton(
                btns, text="SELECT", width=90, fg_color=COLORS["purple3"],
                hover_color=COLORS["purple2"],
                command=lambda k=key: self.pick_region(k),
            ).pack(side="left", padx=4)

        ctk.CTkLabel(
            wrap, text="MOUSE CLICK POINTS", text_color=COLORS["purple"],
            font=ctk.CTkFont(size=16, weight="bold")
        ).pack(anchor="w", padx=18, pady=(16, 6))

        self.point_labels = {}
        point_defs = [
            ("fight_point", "Fight button"),
            ("run_point", "Run button"),
            ("false_swipe_point", "False Swipe move"),
            ("bellsprout_ko_point", "KO move (damaging) — Bellsprout / grind"),
            ("items_point", "Items button"),
            ("pokeball_point", "Poké Ball item"),
            ("greatball_point", "Great Ball item"),
            ("ultraball_point", "Ultra Ball item"),
        ]
        for key, title in point_defs:
            row = ctk.CTkFrame(wrap, fg_color=COLORS["panel2"], corner_radius=10)
            row.pack(fill="x", padx=18, pady=4)
            ctk.CTkLabel(row, text=title, text_color=COLORS["text"], font=ctk.CTkFont(weight="bold")).pack(side="left", padx=12, pady=10)
            point = getattr(self.settings, key)
            var = ctk.StringVar(value=f"{point.x}, {point.y}")
            self.point_labels[key] = var
            ctk.CTkLabel(row, textvariable=var, text_color=COLORS["purple"]).pack(side="left", padx=10)
            ctk.CTkButton(
                row, text="SELECT", width=90, fg_color=COLORS["purple3"],
                hover_color=COLORS["purple2"],
                command=lambda k=key, t=title: self.pick_point(k, t)
            ).pack(side="right", padx=12)

        ctk.CTkButton(wrap, text="SAVE CALIBRATION", fg_color=COLORS["purple"], hover_color=COLORS["purple2"], command=self.save_from_ui).pack(anchor="e", padx=18, pady=16)

    def _build_controls(self, parent):
        page = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            scrollbar_button_color=COLORS["purple3"],
            scrollbar_button_hover_color=COLORS["purple2"],
        )
        page.pack(fill="both", expand=True)

        wrap = self.glass_frame(page)
        wrap.pack(fill="both", expand=True, padx=8, pady=8)
        ctk.CTkLabel(wrap, text="GAME CONTROLS", text_color=COLORS["purple"], font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w", padx=18, pady=(16, 10))
        self.window_var = ctk.StringVar(value=self.settings.game_window_title)
        self.step_delay_var = ctk.StringVar(value=str(self.settings.step_delay))
        self.step_hold_var = ctk.StringVar(value=str(getattr(self.settings, "step_hold", 0.14)))
        self.action_delay_var = ctk.StringVar(value=str(self.settings.action_delay))
        grid = ctk.CTkFrame(wrap, fg_color="transparent")
        grid.pack(fill="x", padx=18)
        fields = [
            ("Game window title (optional)", self.window_var),
            ("Step timing gap (sec)", self.step_delay_var),
            ("Step timing hold (sec)", self.step_hold_var),
            ("Mouse action delay", self.action_delay_var),
        ]
        for i, (label, var) in enumerate(fields):
            self._field(grid, label, var, i)

        ctk.CTkLabel(
            wrap,
            text="For fullscreen: leave window title blank, press F6, then immediately click the game so it has focus. "
                 "Status will count down 3…2…1 then start moving. If arrows do nothing, switch Move keys to WASD on the Farm tab.",
            text_color=COLORS["muted"], wraplength=850, justify="left"
        ).pack(anchor="w", padx=18, pady=14)

        ctk.CTkLabel(
            wrap,
            text=f"UPDATES  •  v{app_updater.APP_VERSION_NAME} ({app_updater.APP_VERSION_CODE})",
            text_color=COLORS["purple"],
            font=ctk.CTkFont(size=16, weight="bold"),
        ).pack(anchor="w", padx=18, pady=(8, 4))
        ctk.CTkLabel(wrap, textvariable=self.update_status_var, text_color=COLORS["muted"], wraplength=850, justify="left").pack(anchor="w", padx=18)
        upd_row = ctk.CTkFrame(wrap, fg_color="transparent")
        upd_row.pack(fill="x", padx=18, pady=10)
        ctk.CTkButton(
            upd_row, text="CHECK FOR UPDATE", fg_color=COLORS["purple"],
            hover_color=COLORS["purple2"], command=self.check_for_update,
        ).pack(side="left")
        ctk.CTkButton(
            wrap, text="SAVE CONTROLS", fg_color=COLORS["purple"], hover_color=COLORS["purple2"], command=self.save_from_ui
        ).pack(anchor="e", padx=18, pady=16)

    def _build_stats(self, parent):
        page = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            scrollbar_button_color=COLORS["purple3"],
            scrollbar_button_hover_color=COLORS["purple2"],
        )
        page.pack(fill="both", expand=True)

        wrap = self.glass_frame(page)
        wrap.pack(fill="both", expand=True, padx=8, pady=8)
        ctk.CTkLabel(
            wrap,
            text="SESSION STATS",
            text_color=COLORS["purple"],
            font=ctk.CTkFont(size=18, weight="bold"),
        ).pack(anchor="w", padx=18, pady=(16, 4))
        ctk.CTkLabel(
            wrap,
            text="Counts reset each time you press Start / F6.",
            text_color=COLORS["muted"],
        ).pack(anchor="w", padx=18, pady=(0, 14))

        self.stats_caught_var = ctk.StringVar(value="0")
        self.stats_fled_var = ctk.StringVar(value="0")
        self.stats_encounters_var = ctk.StringVar(value="0")
        self.stats_balls_var = ctk.StringVar(value="0")

        for label, var in [
            ("Successful catches", self.stats_caught_var),
            ("Times ran (fled)", self.stats_fled_var),
            ("Encounters", self.stats_encounters_var),
            ("Poké Balls thrown", self.stats_balls_var),
        ]:
            box = ctk.CTkFrame(wrap, fg_color=COLORS["panel2"], corner_radius=12)
            box.pack(fill="x", padx=18, pady=6)
            ctk.CTkLabel(
                box, text=label, text_color=COLORS["muted"], font=ctk.CTkFont(size=12)
            ).pack(anchor="w", padx=16, pady=(12, 0))
            ctk.CTkLabel(
                box,
                textvariable=var,
                text_color=COLORS["text"],
                font=ctk.CTkFont(size=28, weight="bold"),
            ).pack(anchor="w", padx=16, pady=(2, 12))

    def _build_snipes(self, parent):
        page = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            scrollbar_button_color=COLORS["purple3"],
            scrollbar_button_hover_color=COLORS["purple2"],
        )
        page.pack(fill="both", expand=True)

        wrap = self.glass_frame(page)
        wrap.pack(fill="both", expand=True, padx=8, pady=8)
        ctk.CTkLabel(
            wrap,
            text="WM SNIPES",
            text_color=COLORS["purple"],
            font=ctk.CTkFont(size=18, weight="bold"),
        ).pack(anchor="w", padx=18, pady=(16, 4))
        ctk.CTkLabel(
            wrap,
            text="Watch a box on any monitor (incl. 2nd screen) for Add me / loot / buried treasure. "
                 "When it appears, farm pauses briefly, clicks, then resumes.",
            text_color=COLORS["muted"],
            wraplength=900,
            justify="left",
        ).pack(anchor="w", padx=18, pady=(0, 12))

        self.snipes_enabled_var = ctk.BooleanVar(value=False)
        ctk.CTkLabel(
            wrap,
            text="Press F7 to start/stop sniping (separate from F6 farming).",
            text_color=COLORS["muted"],
        ).pack(anchor="w", padx=18, pady=(0, 8))
        self.snipes_run_btn = ctk.CTkButton(
            wrap,
            text="START SNIPES (F7)",
            fg_color=COLORS["purple"],
            hover_color=COLORS["purple2"],
            height=40,
            command=self.toggle_snipes,
        )
        self.snipes_run_btn.pack(anchor="w", padx=18, pady=(0, 10))

        self.snipes_status_var = ctk.StringVar(value="Idle")
        self.snipes_entries_var = ctk.StringVar(
            value=f"Entries this session: {self.snipes.entries}"
        )
        status_row = ctk.CTkFrame(wrap, fg_color=COLORS["panel2"], corner_radius=10)
        status_row.pack(fill="x", padx=18, pady=6)
        ctk.CTkLabel(status_row, text="Status", text_color=COLORS["muted"]).pack(
            anchor="w", padx=12, pady=(8, 0)
        )
        ctk.CTkLabel(
            status_row, textvariable=self.snipes_status_var, text_color=COLORS["text"]
        ).pack(anchor="w", padx=12, pady=(0, 4))
        ctk.CTkLabel(
            status_row,
            textvariable=self.snipes_entries_var,
            text_color=COLORS["purple"],
            font=ctk.CTkFont(size=12),
        ).pack(anchor="w", padx=12, pady=(0, 8))

        self.snipes_region_var = ctk.StringVar(
            value=(
                f"{self.settings.snipes_region.x}, {self.settings.snipes_region.y}, "
                f"{self.settings.snipes_region.w}, {self.settings.snipes_region.h}"
            )
        )
        if not hasattr(self, "region_labels"):
            self.region_labels = {}
        self.region_labels["snipes_region"] = self.snipes_region_var

        row = ctk.CTkFrame(wrap, fg_color=COLORS["panel2"], corner_radius=10)
        row.pack(fill="x", padx=18, pady=5)
        text = ctk.CTkFrame(row, fg_color="transparent")
        text.pack(side="left", fill="x", expand=True, padx=12, pady=8)
        ctk.CTkLabel(
            text, text="Watch box (Loot / Add me panel)", text_color=COLORS["text"],
            font=ctk.CTkFont(weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            text,
            text="Drag around the INCOMING / Loot Drop strip (works on 2nd monitor)",
            text_color=COLORS["muted"],
        ).pack(anchor="w")
        ctk.CTkLabel(row, textvariable=self.snipes_region_var, text_color=COLORS["purple"]).pack(
            side="left", padx=8
        )
        btns = ctk.CTkFrame(row, fg_color="transparent")
        btns.pack(side="right", padx=8)
        ctk.CTkButton(
            btns, text="CLEAR", width=70, fg_color=COLORS["panel"],
            hover_color=COLORS["purple3"],
            command=lambda: self.clear_region("snipes_region"),
        ).pack(side="left", padx=4)
        ctk.CTkButton(
            btns, text="SELECT", width=90, fg_color=COLORS["purple3"],
            hover_color=COLORS["purple2"],
            command=lambda: self.pick_region("snipes_region", any_monitor=True),
        ).pack(side="left", padx=4)

        self.snipes_point_var = ctk.StringVar(
            value=f"{self.settings.snipes_click_point.x}, {self.settings.snipes_click_point.y}"
        )
        if not hasattr(self, "point_labels"):
            self.point_labels = {}
        self.point_labels["snipes_click_point"] = self.snipes_point_var

        row2 = ctk.CTkFrame(wrap, fg_color=COLORS["panel2"], corner_radius=10)
        row2.pack(fill="x", padx=18, pady=5)
        text2 = ctk.CTkFrame(row2, fg_color="transparent")
        text2.pack(side="left", fill="x", expand=True, padx=12, pady=8)
        ctk.CTkLabel(
            text2, text="Add me click point", text_color=COLORS["text"],
            font=ctk.CTkFont(weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            text2,
            text="When Add me is on screen, SELECT and click the button once",
            text_color=COLORS["muted"],
        ).pack(anchor="w")
        ctk.CTkLabel(row2, textvariable=self.snipes_point_var, text_color=COLORS["purple"]).pack(
            side="left", padx=8
        )
        ctk.CTkButton(
            row2, text="SELECT", width=90, fg_color=COLORS["purple3"],
            hover_color=COLORS["purple2"],
            command=lambda: self.pick_point(
                "snipes_click_point", "Add me button", any_monitor=True
            ),
        ).pack(side="right", padx=12)

        self.snipes_hint_var = ctk.StringVar(value=self.settings.snipes_text_hint or "add me")
        self.snipes_poll_var = ctk.StringVar(value=str(self.settings.snipes_poll_sec))
        self.snipes_cool_var = ctk.StringVar(value=str(self.settings.snipes_cooldown_sec))
        grid = ctk.CTkFrame(wrap, fg_color="transparent")
        grid.pack(fill="x", padx=18, pady=10)
        self._field(grid, "OCR text to find", self.snipes_hint_var, 0)
        self._field(grid, "Poll interval (sec)", self.snipes_poll_var, 1)
        self._field(grid, "Cooldownoldown after click (sec)", self.snipes_cool_var, 2)

        ctk.CTkButton(
            wrap,
            text="SAVE SNIPES SETTINGS",
            fg_color=COLORS["purple"],
            hover_color=COLORS["purple2"],
            command=self.save_snipes_from_ui,
        ).pack(anchor="e", padx=18, pady=16)

    def _build_pvp(self, parent):
        page = ctk.CTkScrollableFrame(
            parent,
            fg_color="transparent",
            scrollbar_button_color=COLORS["purple3"],
            scrollbar_button_hover_color=COLORS["purple2"],
        )
        page.pack(fill="both", expand=True)

        wrap = self.glass_frame(page)
        wrap.pack(fill="both", expand=True, padx=8, pady=8)

        ctk.CTkLabel(
            wrap,
            text="PVP HELPER",
            text_color=COLORS["purple"],
            font=ctk.CTkFont(size=16, weight="bold"),
        ).pack(anchor="w", padx=18, pady=(16, 4))
        ctk.CTkLabel(
            wrap,
            text="Uses its own OCR boxes (not the farm Opponent name). Reads their mon + yours,\n"
            "shows THEM / YOU matchups, base-speed Faster/Slower/TIE, and FIGHT / NEUTRAL / SWAP.\n"
            "F8 toggles PvP. If farm is running, F8 stops farm first.",
            text_color=COLORS["muted"],
            justify="left",
            wraplength=720,
        ).pack(anchor="w", padx=18, pady=(0, 12))

        if not hasattr(self, "region_labels"):
            self.region_labels = {}

        def _region_row(key: str, title: str, hint: str, region: Region):
            var = ctk.StringVar(value=f"{region.x}, {region.y}, {region.w}, {region.h}")
            self.region_labels[key] = var
            row = ctk.CTkFrame(wrap, fg_color=COLORS["panel2"], corner_radius=10)
            row.pack(fill="x", padx=18, pady=5)
            textf = ctk.CTkFrame(row, fg_color="transparent")
            textf.pack(side="left", fill="x", expand=True, padx=12, pady=8)
            ctk.CTkLabel(
                textf, text=title, text_color=COLORS["text"],
                font=ctk.CTkFont(weight="bold"),
            ).pack(anchor="w")
            ctk.CTkLabel(textf, text=hint, text_color=COLORS["muted"]).pack(anchor="w")
            ctk.CTkLabel(row, textvariable=var, text_color=COLORS["purple"]).pack(
                side="left", padx=8
            )
            btns = ctk.CTkFrame(row, fg_color="transparent")
            btns.pack(side="right", padx=8)
            ctk.CTkButton(
                btns, text="CLEAR", width=70, fg_color=COLORS["panel"],
                hover_color=COLORS["purple3"],
                command=lambda k=key: self.clear_region(k),
            ).pack(side="left", padx=4)
            ctk.CTkButton(
                btns, text="SELECT", width=90, fg_color=COLORS["purple3"],
                hover_color=COLORS["purple2"],
                command=lambda k=key: self.pick_region(k),
            ).pack(side="left", padx=4)

        _region_row(
            "pvp_opponent_region",
            "PvP opponent name",
            "Crop tightly on THEIR nameplate (or VS Wild title area)",
            self.settings.pvp_opponent_region,
        )
        _region_row(
            "pvp_my_region",
            "PvP my Pokémon name",
            "Crop tightly on YOUR nameplate in battle",
            self.settings.pvp_my_region,
        )

        self.pvp_status_var = ctk.StringVar(value="PvP Helper OFF")
        self.pvp_seen_var = ctk.StringVar(value="Them: —   You: —")
        self.pvp_matchup_var = ctk.StringVar(value="Verdict: —")

        btn_row = ctk.CTkFrame(wrap, fg_color="transparent")
        btn_row.pack(fill="x", padx=18, pady=8)
        self.pvp_toggle_btn = ctk.CTkButton(
            btn_row,
            text="START PVP HELPER (F8)",
            fg_color=COLORS["purple"],
            hover_color=COLORS["purple2"],
            height=44,
            command=self.toggle_pvp,
        )
        self.pvp_toggle_btn.pack(side="left", fill="x", expand=True)

        ctk.CTkLabel(
            wrap,
            textvariable=self.pvp_status_var,
            text_color=COLORS["success"],
            font=ctk.CTkFont(weight="bold"),
        ).pack(anchor="w", padx=18, pady=(8, 2))
        ctk.CTkLabel(
            wrap, textvariable=self.pvp_seen_var, text_color=COLORS["text"]
        ).pack(anchor="w", padx=18, pady=2)
        ctk.CTkLabel(
            wrap,
            textvariable=self.pvp_matchup_var,
            text_color=COLORS["text"],
            justify="left",
            font=ctk.CTkFont(family="Consolas", size=13),
        ).pack(anchor="w", padx=18, pady=(2, 16))

        tip = self.glass_frame(page)
        tip.pack(fill="x", padx=8, pady=(0, 8))
        ctk.CTkLabel(
            tip,
            text="Calibrate both PvP name boxes above. Overlay stays on while PvP is ON "
            "(click-through). Farm Opponent name calibration is unused by PvP.",
            text_color=COLORS["muted"],
            wraplength=720,
            justify="left",
        ).pack(anchor="w", padx=18, pady=12)

    def toggle_pvp(self) -> None:
        if self._pvp_on:
            self.stop_pvp()
        else:
            self.start_pvp()

    def start_pvp(self) -> None:
        self.save_from_ui()
        if not self.settings.pvp_opponent_region.valid():
            self.status_var.set("Calibrate PvP opponent name on the PvP Helper tab")
            if hasattr(self, "pvp_status_var"):
                self.pvp_status_var.set("Need PvP opponent name region")
            return
        if not self.settings.pvp_my_region.valid():
            self.status_var.set("Calibrate PvP my Pokémon name on the PvP Helper tab")
            if hasattr(self, "pvp_status_var"):
                self.pvp_status_var.set("Need PvP my Pokémon name region")
            return

        if getattr(self, "_running", False) or (
            self.bot.thread and self.bot.thread.is_alive()
        ):
            self.stop_bot()
            self.status_var.set("Farm stopped — starting PvP Helper")

        self._pvp_on = True
        if hasattr(self, "pvp_toggle_btn"):
            self.pvp_toggle_btn.configure(text="STOP PVP HELPER (F8)")
        if hasattr(self, "pvp_status_var"):
            self.pvp_status_var.set("PvP Helper ON")

        self._pvp_overlay.show()
        self._pvp_overlay.set_content(
            "Waiting for opponent name…",
            "YOU: —\nWaiting for your Pokémon…",
            "—",
            "#94A3B8",
            "—",
            "#94A3B8",
        )

        def identify(raw: str) -> tuple[str, int]:
            cleaned = BotEngine._clean_name(raw) if raw else ""
            if not cleaned:
                return "", 0
            return self.bot.pokemon_identity(cleaned)

        def on_result(payload: dict) -> None:
            self.after(0, lambda p=payload: self._apply_pvp_result(p))

        if self._pvp_scanner is not None:
            self._pvp_scanner.stop()
        opp_reader = PvpNameReader(
            self.bot.vision,
            self.settings.pvp_opponent_region,
            identify,
            use_wild_hud=True,
            label="opponent",
        )
        my_reader = PvpNameReader(
            self.bot.vision,
            self.settings.pvp_my_region,
            identify,
            use_wild_hud=False,
            label="my mon",
        )
        self._pvp_scanner = PvpScanner(
            opponent_reader=opp_reader,
            my_reader=my_reader,
            on_result=on_result,
            poll_sec=0.45,
        )
        self._pvp_scanner.start()

    def stop_pvp(self) -> None:
        self._pvp_on = False
        if self._pvp_scanner is not None:
            self._pvp_scanner.stop()
            self._pvp_scanner = None
        self._pvp_overlay.hide()
        if hasattr(self, "pvp_toggle_btn"):
            self.pvp_toggle_btn.configure(text="START PVP HELPER (F8)")
        if hasattr(self, "pvp_status_var"):
            self.pvp_status_var.set("PvP Helper OFF")
        if hasattr(self, "pvp_seen_var"):
            self.pvp_seen_var.set("Them: —   You: —")
        if hasattr(self, "pvp_matchup_var"):
            self.pvp_matchup_var.set("Verdict: —")

    def _apply_pvp_result(self, payload: dict) -> None:
        if not self._pvp_on:
            return
        opp = payload.get("opp_species") or ""
        mine = payload.get("my_species") or ""
        verdict = payload.get("verdict") or "—"
        if hasattr(self, "pvp_seen_var"):
            self.pvp_seen_var.set(
                f"Them: {opp or payload.get('opp_raw') or '—'} "
                f"({payload.get('opp_conf', 0)}%)   "
                f"You: {mine or payload.get('my_raw') or '—'} "
                f"({payload.get('my_conf', 0)}%)"
            )
        if hasattr(self, "pvp_matchup_var"):
            self.pvp_matchup_var.set(
                f"Speed: {payload.get('speed') or '—'}   Verdict: {verdict}"
            )
        self._pvp_overlay.set_content(
            str(payload.get("body") or "—"),
            str(payload.get("you_line") or "YOU: —"),
            str(payload.get("speed") or "—"),
            str(payload.get("speed_color") or "#94A3B8"),
            str(verdict),
            str(payload.get("verdict_color") or "#94A3B8"),
        )

    def _play_pvp_matrix_gag(self) -> None:
        try:
            self._pvp_overlay.play_matrix_gag()
        except Exception as e:
            print(f"Matrix gag failed: {e}")

    def check_for_update(self):
        self.update_status_var.set("Checking GitHub…")
        self.update_idletasks()

        def worker():
            try:
                info = app_updater.check_for_update()
                if info is None:
                    self.after(
                        0,
                        lambda: self.update_status_var.set(
                            f"You're on the latest version (v{app_updater.APP_VERSION_NAME})"
                        ),
                    )
                    return

                UPDATE_DIR.mkdir(parents=True, exist_ok=True)
                self.after(
                    0,
                    lambda: self.update_status_var.set(
                        f"Downloading update v{info.version_name}…"
                    ),
                )
                saved = app_updater.download_update(info, UPDATE_DIR)
                new_exe = app_updater.resolve_update_exe(saved, UPDATE_DIR)

                if getattr(sys, "frozen", False):
                    current = Path(sys.executable).resolve()
                    bat = app_updater.apply_exe_update(
                        new_exe, current, wait_pid=os.getpid()
                    )

                    def ready_apply():
                        self.update_status_var.set(
                            f"Update v{info.version_name} downloaded.\n"
                            "Installing — app will close. Reopen Farmin Trap "
                            "when it finishes (or wait for auto-relaunch).\n"
                            "Your FarminTrap_Data calibrations are kept "
                            "(config.json + auto backup)."
                        )
                        self.after(600, lambda: self._apply_downloaded_update(bat))

                    self.after(0, ready_apply)
                    return

                # Dev / non-frozen: just report where the file landed.
                self.after(
                    0,
                    lambda: self.update_status_var.set(
                        f"Update v{info.version_name} saved to:\n{new_exe}"
                    ),
                )
            except Exception as exc:
                self.after(
                    0, lambda: self.update_status_var.set(f"Update check failed: {exc}")
                )

        threading.Thread(target=worker, daemon=True).start()

    def _apply_downloaded_update(self, bat_path: Path):
        try:
            self.update_status_var.set("Installing update — closing…")
            self.update_idletasks()
            app_updater.launch_apply_and_exit(bat_path)
            # Quit fully so Windows releases the .exe lock for the updater script.
            self.quit()
            self.destroy()
            os._exit(0)
        except Exception as exc:
            self.update_status_var.set(f"Apply failed: {exc}")

    def _field(self, parent, label, var, col):
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(row=col // 3, column=col % 3, sticky="ew", padx=5, pady=5)
        parent.grid_columnconfigure(col % 3, weight=1)
        ctk.CTkLabel(cell, text=label, text_color=COLORS["muted"]).pack(anchor="w")
        ctk.CTkEntry(cell, textvariable=var, fg_color=COLORS["glass"], border_color=COLORS["purple3"], height=38).pack(fill="x")

    def _combo(self, parent, label, var, values, col):
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(row=0, column=col, sticky="ew", padx=5)
        parent.grid_columnconfigure(col, weight=1)
        ctk.CTkLabel(cell, text=label, text_color=COLORS["muted"]).pack(anchor="w")
        ctk.CTkComboBox(cell, variable=var, values=values, fg_color=COLORS["glass"], border_color=COLORS["purple"], button_color=COLORS["purple3"], height=38).pack(fill="x")

    def pick_region(self, key, *, any_monitor: bool = False):
        self.withdraw()
        self.after(
            300,
            lambda: RegionPicker(
                self,
                lambda r: self.region_selected(key, r),
                any_monitor=any_monitor,
            ),
        )

    def region_selected(self, key, region):
        setattr(self.settings, key, region)
        if key in self.region_labels:
            self.region_labels[key].set(f"{region.x}, {region.y}, {region.w}, {region.h}")
        self.settings.save()
        self.deiconify()
        self.lift()

    def clear_region(self, key):
        setattr(self.settings, key, Region())
        if key in self.region_labels:
            self.region_labels[key].set("0, 0, 0, 0")
        self.settings.save()
        if hasattr(self, "status_var"):
            self.status_var.set(f"Cleared {key.replace('_', ' ')}")

    def pick_point(self, key, title, *, any_monitor: bool = False):
        self.withdraw()
        self.after(
            300,
            lambda: PointPicker(
                self,
                lambda p: self.point_selected(key, p),
                title,
                any_monitor=any_monitor,
            ),
        )

    def point_selected(self, key, point):
        setattr(self.settings, key, point)
        if key in self.point_labels:
            self.point_labels[key].set(f"{point.x}, {point.y}")
        self.settings.save()
        self.deiconify()
        self.lift()

    def save_snipes_from_ui(self):
        try:
            self.settings.snipes_text_hint = (
                self.snipes_hint_var.get().strip() or "add me"
            )
            self.settings.snipes_poll_sec = max(
                0.6, float(self.snipes_poll_var.get())
            )
            self.settings.snipes_cooldown_sec = max(
                5.0, float(self.snipes_cool_var.get())
            )
            self.settings.save()
            self.snipes.settings = self.settings
            self.bot.settings = self.settings
            if hasattr(self, "status_var"):
                self.status_var.set("Snipes settings saved — press F7 to run")
        except ValueError:
            if hasattr(self, "status_var"):
                self.status_var.set("Check snipes numeric fields")

    def toggle_snipes(self):
        """F7 — start/stop snipes independently from farming."""
        try:
            if self._sniping:
                self.stop_snipes()
            else:
                self.start_snipes()
        except Exception as exc:
            app_log(f"F7 snipes error: {exc}")
            # Never spam modal dialogs during hotkey storms — status line only.
            try:
                if hasattr(self, "status_var"):
                    self.status_var.set(f"Snipes error: {exc}")
            except Exception:
                pass

    def start_snipes(self):
        self.save_snipes_from_ui()
        self.snipes.settings = self.settings
        if not self.settings.snipes_region.valid():
            msg = "Calibrate the Snipes watch box first (Snipes tab → SELECT)."
            self.snipes_status_var.set("Need watch box calibrated")
            if hasattr(self, "status_var"):
                self.status_var.set(msg)
            return
        if not self.settings.snipes_click_point.valid():
            msg = (
                "Calibrate the Add me click point first "
                "(Snipes tab → SELECT when Add me is visible)."
            )
            self.snipes_status_var.set("Need Add me click point")
            if hasattr(self, "status_var"):
                self.status_var.set(msg)
            return
        self.settings.snipes_enabled = True
        try:
            self.settings.save()
        except Exception as e:
            app_log(f"Snipes start: config save skipped ({e})")
        self.snipes.start()
        self._sniping = True
        self.snipes_status_var.set("SNIPING — watching for Add me")
        if hasattr(self, "snipes_run_btn"):
            self.snipes_run_btn.configure(text="STOP SNIPES (F7)", fg_color=COLORS["panel2"])
        if hasattr(self, "status_var"):
            self.status_var.set("Snipes running (F7 to stop)")
        self._sync_run_indicators()
        self.lift()
        try:
            self.focus_force()
        except Exception:
            pass

    def stop_snipes(self):
        self.snipes.stop()
        self._sniping = False
        self.settings.snipes_enabled = False
        try:
            self.settings.save()
        except Exception as e:
            app_log(f"Snipes stop: config save skipped ({e})")
        self.snipes_status_var.set("Stopped")
        if hasattr(self, "snipes_run_btn"):
            self.snipes_run_btn.configure(
                text="START SNIPES (F7)", fg_color=COLORS["purple"]
            )
        if hasattr(self, "status_var"):
            self.status_var.set("Snipes stopped")
        self._sync_run_indicators()

    def _toggle_snipes_enabled(self):
        # Kept for compatibility — F7 is the real start/stop.
        self.toggle_snipes()

    def _start_snipes_watcher(self):
        self.start_snipes()

    def save_from_ui(self):
        try:
            self.settings.target_pokemon = self.target_var.get()
            self.settings.target_pokemon_2 = self.target2_var.get().strip()
            self.settings.catch_goal = max(1, int(self.goal_var.get()))
            self.settings.catch_any_shiny = bool(self.shiny_var.get())
            self.settings.shinies_count_toward_goal = bool(self.shiny_goal_var.get())
            self.settings.ko_bellsprout_instead_of_flee = bool(self.ko_bellsprout_var.get())
            self.settings.ko_trash_instead_of_flee = bool(self.ko_trash_var.get())
            self.settings.use_false_swipe = bool(self.use_false_swipe_var.get())
            try:
                self.settings.max_false_swipes = max(
                    1, min(8, int(float(self.max_fs_var.get())))
                )
            except Exception:
                self.settings.max_false_swipes = 3
            self.settings.humanize_inputs = bool(self.humanize_var.get())
            self.settings.allow_poke_ball = bool(self.allow_poke_var.get())
            self.settings.allow_great_ball = bool(self.allow_great_var.get())
            self.settings.allow_ultra_ball = bool(self.allow_ultra_var.get())
            self.settings.stop_when_ball_unavailable = bool(self.stop_ball_var.get())
            self.settings.ball_priority = self.ball_priority_var.get().strip() or "Poké Ball"
            self.settings.movement_mode = self.mode_var.get()
            self.settings.movement_keys = self.keys_var.get()
            self.settings.left_steps = max(0, int(self.left_var.get()))
            self.settings.right_steps = max(0, int(self.right_var.get()))
            self.settings.up_steps = max(0, int(self.up_var.get()))
            self.settings.down_steps = max(0, int(self.down_var.get()))
            self.settings.game_window_title = self.window_var.get().strip()
            self.settings.step_delay = max(0.03, float(self.step_delay_var.get()))
            self.settings.step_hold = max(0.05, float(self.step_hold_var.get()))
            self.settings.action_delay = max(0.2, float(self.action_delay_var.get()))
            self.settings.save()
            self.status_var.set("Settings saved")
        except ValueError:
            self.status_var.set("Check numeric fields")

    def start_bot(self):
        if self.bot.thread and self.bot.thread.is_alive():
            return
        # Farm and PvP stay separate.
        if self._pvp_on:
            self.stop_pvp()
        self.save_from_ui()
        required_regions = [
            self.settings.battle_region, self.settings.name_region,
            self.settings.message_region,
        ]
        required_points = [
            self.settings.run_point,
            self.settings.items_point,
        ]
        if self.settings.use_false_swipe:
            required_regions.append(self.settings.hp_region)
            required_points.extend([self.settings.fight_point, self.settings.false_swipe_point])
        if self.settings.ko_bellsprout_instead_of_flee or self.settings.ko_trash_instead_of_flee:
            if not self.settings.use_false_swipe:
                required_points.append(self.settings.fight_point)
            required_points.append(self.settings.bellsprout_ko_point)

        approved = self.settings.enabled_balls_in_priority()
        if not approved:
            self.status_var.set("Enable at least one approved ball type")
            return
        for ball in approved:
            if not self.settings.point_for_ball(ball).valid():
                self.status_var.set(f"Calibrate the click point for {ball}")
                return
        need_ball_ocr = True  # never blind-click a replaced inventory slot
        if need_ball_ocr and not self.settings.ball_name_region.valid():
            self.status_var.set("Calibrate 'Bag ball name(s)' so the bot can verify ball type")
            return

        if not all(r.valid() for r in required_regions) or not all(p.valid() for p in required_points):
            if (
                (self.settings.ko_bellsprout_instead_of_flee or self.settings.ko_trash_instead_of_flee)
                and not self.settings.bellsprout_ko_point.valid()
            ):
                self.status_var.set("Calibrate 'KO move' (or turn KO options off)")
            elif self.settings.use_false_swipe and (
                not self.settings.false_swipe_point.valid() or not self.settings.hp_region.valid()
            ):
                self.status_var.set("Calibrate False Swipe + HP bar (or turn False Swipe off)")
            else:
                self.status_var.set("Finish screen and mouse calibration before starting")
            return
        self.bot.settings = self.settings
        self.set_running_ui(True)
        # Keep the window open — do not minimize on Start.
        self.bot.start()

    def stop_bot(self):
        self.bot.stop()
        self.set_running_ui(False)

    def set_running_ui(self, running: bool) -> None:
        self._running = bool(running)
        if running:
            self.start_btn.configure(state="disabled", text="RUNNING…")
            self.run_indicator.configure(border_color=COLORS["success"], fg_color="#0F1F14")
            self.run_dot.configure(text_color=COLORS["success"])
            if not getattr(self, "_pulse_job", None):
                self._pulse_indicator()
        else:
            self.start_btn.configure(state="normal", text="START FARMING (F6)")
            job = getattr(self, "_pulse_job", None)
            if job is not None and not self._sniping:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
                self._pulse_job = None
        self._sync_run_indicators()

    def _overlay_title(self) -> str:
        if self._running and self._sniping:
            return "FARMING ACTIVE SE"
        if self._running:
            return "FARMING ACTIVE"
        if self._sniping:
            return "SNIPING ACTIVE"
        return ""

    def _sync_run_indicators(self) -> None:
        """Main pill + floating overlay reflect farm and/or snipes."""
        title = self._overlay_title()
        if self._running or self._sniping:
            self.run_indicator.configure(border_color=COLORS["success"], fg_color="#0F1F14")
            self.run_dot.configure(text_color=COLORS["success"])
            if self._running and self._sniping:
                self.run_label.configure(text="FARM+SE", text_color=COLORS["success"])
                self.activity_var.set("Farming + sniping (SE) — F12 stop farm • F7 stop snipes")
            elif self._running:
                self.run_label.configure(text="RUNNING", text_color=COLORS["success"])
                self.activity_var.set("Bot is working — press F12 to stop farm")
            else:
                self.run_label.configure(text="SNIPING", text_color=COLORS["success"])
                self.activity_var.set("Snipes watching — press F7 to stop")
            self.activity_strip.configure(border_color=COLORS["success"], fg_color="#0F1F14")
            self._show_overlay()
            self._update_overlay_text(title)
            if not getattr(self, "_pulse_job", None):
                self._pulse_indicator()
        else:
            self.run_indicator.configure(border_color=COLORS["muted"], fg_color=COLORS["panel2"])
            self.run_dot.configure(text_color=COLORS["muted"])
            self.run_label.configure(text="IDLE", text_color=COLORS["muted"])
            self.activity_strip.configure(border_color=COLORS["muted"], fg_color=COLORS["panel2"])
            self.activity_var.set("Bot is idle")
            self._hide_overlay()
            job = getattr(self, "_pulse_job", None)
            if job is not None:
                try:
                    self.after_cancel(job)
                except Exception:
                    pass
                self._pulse_job = None

    def _pulse_indicator(self) -> None:
        if not self._running and not self._sniping:
            self._pulse_job = None
            return
        self._pulse_on = not self._pulse_on
        color = COLORS["success"] if self._pulse_on else "#86EFAC"
        self.run_dot.configure(text_color=color)
        try:
            if getattr(self, "_overlay_dot", None) is not None and self._overlay_dot.winfo_exists():
                self._overlay_dot.configure(text_color=color)
        except Exception:
            pass
        self._pulse_job = self.after(450, self._pulse_indicator)

    def _update_overlay_text(self, title: str) -> None:
        label = getattr(self, "_overlay_label", None)
        if label is None:
            return
        try:
            if label.winfo_exists():
                label.configure(text=title or "ACTIVE")
        except Exception:
            pass

    def _show_overlay(self) -> None:
        title = self._overlay_title() or "ACTIVE"
        if getattr(self, "_overlay", None) is not None:
            try:
                if self._overlay.winfo_exists():
                    self._overlay.deiconify()
                    self._overlay.lift()
                    self._update_overlay_text(title)
                    return
            except Exception:
                pass
        overlay = ctk.CTkToplevel(self)
        overlay.title("")
        # Wider so "FARMING ACTIVE SE" fits.
        overlay.geometry("260x56+24+24")
        overlay.attributes("-topmost", True)
        overlay.resizable(False, False)
        overlay.configure(fg_color="#0B1210")
        try:
            overlay.overrideredirect(True)
        except Exception:
            pass
        try:
            overlay.attributes("-topmost", True)
            overlay.lift()
            overlay.update_idletasks()
        except Exception:
            pass
        frame = ctk.CTkFrame(
            overlay, fg_color="#0F1F14", corner_radius=12,
            border_width=1, border_color=COLORS["success"]
        )
        frame.pack(fill="both", expand=True, padx=2, pady=2)
        self._overlay_dot = ctk.CTkLabel(
            frame, text="●", text_color=COLORS["success"],
            font=ctk.CTkFont(size=16)
        )
        self._overlay_dot.pack(side="left", padx=(14, 6), pady=12)
        self._overlay_label = ctk.CTkLabel(
            frame, text=title, text_color=COLORS["success"],
            font=ctk.CTkFont(size=14, weight="bold")
        )
        self._overlay_label.pack(side="left", padx=(0, 14), pady=12)
        self._overlay = overlay

    def _hide_overlay(self) -> None:
        overlay = getattr(self, "_overlay", None)
        if overlay is None:
            return
        try:
            if overlay.winfo_exists():
                overlay.destroy()
        except Exception:
            pass
        self._overlay = None
        self._overlay_label = None

    def _setup_hotkeys(self) -> None:
        # pynput runs off the Tk thread — marshal start/stop back onto the UI loop.
        # Debounce key-repeat storms (esp. F7) so one hold can't flip snipes 50×/sec.
        def _schedule(name: str, fn, cooldown: float = 0.55) -> None:
            now = time.monotonic()
            last = self._hotkey_last.get(name, 0.0)
            if (now - last) < cooldown:
                return
            self._hotkey_last[name] = now
            self.after(0, fn)

        def on_press(key):
            try:
                if key == keyboard.Key.f12:
                    _schedule("f12", self.stop_bot)
                elif key == keyboard.Key.f6:
                    _schedule("f6", self.start_bot)
                elif key == keyboard.Key.f7:
                    _schedule("f7", self.toggle_snipes, 0.65)
                elif key == keyboard.Key.f8:
                    _schedule("f8", self.toggle_pvp)
                elif key == keyboard.Key.f2:
                    _schedule("f2", self._play_pvp_matrix_gag, 1.2)
            except Exception as e:
                print(f"Hotkey error: {e}")

        self._hotkey_listener = keyboard.Listener(on_press=on_press)
        self._hotkey_listener.daemon = True
        self._hotkey_listener.start()

    def poll_events(self):
        try:
            while True:
                kind, value = self.q.get_nowait()
                if kind == "status":
                    text = str(value)
                    self.status_var.set(text)
                    if self._running:
                        self.activity_var.set(f"Working: {text}")
                elif kind == "detected":
                    self.detected_var.set(str(value))
                elif kind == "caught":
                    self.caught_var.set(str(value))
                    if hasattr(self, "stats_caught_var"):
                        self.stats_caught_var.set(str(value))
                elif kind == "shinies":
                    self.shinies_var.set(str(value))
                elif kind == "encounters":
                    self.encounters_var.set(str(value))
                    if hasattr(self, "stats_encounters_var"):
                        self.stats_encounters_var.set(str(value))
                elif kind == "fled":
                    if hasattr(self, "stats_fled_var"):
                        self.stats_fled_var.set(str(value))
                elif kind == "balls":
                    if hasattr(self, "stats_balls_var"):
                        self.stats_balls_var.set(str(value))
                elif kind == "hp":
                    self.hp_var.set(f"{float(value)*100:.1f}%")
                elif kind == "running":
                    self.set_running_ui(bool(value))
                elif kind == "snipes":
                    if hasattr(self, "snipes_status_var"):
                        self.snipes_status_var.set(str(value))
                elif kind == "snipes_entries":
                    if hasattr(self, "snipes_entries_var"):
                        self.snipes_entries_var.set(f"Entries this session: {value}")
        except queue.Empty:
            pass
        self.after(100, self.poll_events)

    def on_close(self):
        self.stop_pvp()
        self.snipes.stop()
        self.bot.stop()
        self._hide_overlay()
        self._stop_matrix_rain()
        if getattr(self, "_hotkey_listener", None):
            self._hotkey_listener.stop()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
