#!/usr/bin/env python3
"""
Generates the Fusion (connected glass) files of a resource pack from its textures.

For every image found in assets/<namespace>/textures/block/**:
  - creates  <image>.png.mcmeta           (fusion connecting / pieced)
  - creates  models/block/<image>.json    (cube_all + fusion:connecting)
  - if <image>_edge.png exists, also creates the pane:
        models/block/templates/template_glass_pane_*.json  (if missing)
        models/block/panes/<image>_pane_*.json             (7 models)
        blockstates/<image>_pane.json
        fusion/model_modifiers/blocks/pane_culling_fix.json (target added)

For every image, the script asks for the render_type: translucent or cutout.

Usage:
    python generate_glass_models.py                  # current folder (the one containing assets/)
    python generate_glass_models.py --root path/to/pack
    python generate_glass_models.py --dry-run        # writes nothing
    python generate_glass_models.py --force          # regenerate even if the model exists
    python generate_glass_models.py -n undergarden   # a single namespace
    python generate_glass_models.py --new            # create folders + transparent images
    python generate_glass_models.py --build-pieced   # fill in tiles 3 to 5 of the textures
    python generate_glass_models.py --local-templates   # pane templates inside each mod

Pane templates: by default they are created ONCE in
  assets/fcg-compat/models/block/templates/ and shared by every mod
  (--templates-namespace to rename it, --local-templates for one set per mod).

--build-pieced: starting from the first 2 tiles (16x16) of each texture
    tile 1 = all borders               tile 2 = no border
  it generates:
    tile 3 = left + right borders only
    tile 4 = top + bottom borders only
    tile 5 = no border, except the 4 corner pixels (1 px each)
  The border thickness is detected automatically (--border N to force it).
  Animated textures (16 px-high frames stacked vertically) are handled frame by frame.
  Requires Pillow (pip install pillow).
"""

import argparse
import json
import re
import struct
import sys
import zlib
from pathlib import Path

# --------------------------------------------------------------------------- #
# Pane templates (identical for every block)
# --------------------------------------------------------------------------- #

TEMPLATES = {
    "template_glass_pane_noside": """{
  "ambientocclusion": false,
  "textures": {
    "particle": "#pane"
  },
  "elements": [
    {
      "from": [7, 0, 7],
      "to": [9, 16, 9],
      "faces": {
        "north": { "texture": "#pane" }
      }
    }
  ]
}
""",
    "template_glass_pane_noside_alt": """{
  "ambientocclusion": false,
  "textures": {
    "particle": "#pane"
  },
  "elements": [
    {
      "from": [7, 0, 7],
      "to": [9, 16, 9],
      "faces": {
        "east": { "texture": "#pane" }
      }
    }
  ]
}
""",
    "template_glass_pane_post": """{
  "ambientocclusion": false,
  "textures": {
    "particle": "#pane"
  },
  "elements": [
    {
      "from": [7, 0, 7],
      "to": [9, 16, 9],
      "faces": {
        "down": { "uv": [7, 7, 9, 9], "texture": "#edge" },
        "up": { "uv": [7, 7, 9, 9], "texture": "#edge" }
      }
    }
  ]
}
""",
    "template_glass_pane_side": """{
  "ambientocclusion": false,
  "textures": {
    "particle": "#pane"
  },
  "elements": [
    {
      "from": [7, 0, 0],
      "to": [9, 16, 7],
      "faces": {
        "down": { "uv": [7, 0, 9, 7], "texture": "#edge" },
        "up": { "uv": [7, 0, 9, 7], "texture": "#edge" },
        "north": { "texture": "#edge", "cullface": "north" },
        "west": { "texture": "#pane" },
        "east": { "texture": "#pane" }
      }
    }
  ]
}
""",
    "template_glass_pane_side_alt": """{
  "ambientocclusion": false,
  "textures": {
    "particle": "#pane"
  },
  "elements": [
    {
      "from": [7, 0, 9],
      "to": [9, 16, 16],
      "faces": {
        "down": { "uv": [7, 0, 9, 7], "texture": "#edge" },
        "up": { "uv": [7, 0, 9, 7], "texture": "#edge" },
        "south": { "texture": "#edge", "cullface": "south" },
        "west": { "texture": "#pane" },
        "east": { "texture": "#pane" }
      }
    }
  ]
}
""",
}

# pane model name -> (template used, direction for the "side" models)
PANE_MODELS = {
    "post": ("template_glass_pane_post", None),
    "noside": ("template_glass_pane_noside", None),
    "noside_alt": ("template_glass_pane_noside_alt", None),
    "side_north": ("template_glass_pane_side", "north"),
    "side_east": ("template_glass_pane_side", "east"),
    "side_south": ("template_glass_pane_side_alt", "south"),
    "side_west": ("template_glass_pane_side_alt", "west"),
}

DEFAULT_TEMPLATES_NS = "fcg-compat"

# The 16 vanilla dye colors, used as a prefix by --new (e.g. blue_glass, light_gray_glass)
MC_COLORS = [
    "white", "orange", "magenta", "light_blue", "yellow", "lime", "pink", "gray",
    "light_gray", "cyan", "purple", "blue", "brown", "green", "red", "black",
]

DIAGONALS = [
    "bottom_left", "bottom_right", "left", "right", "top_left", "top_right",
]

# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #


def dump_json(data, indent=2):
    """json.dumps, but keeping short lists ([\"true\"], [7, 0, 7]) on a single line."""
    text = json.dumps(data, indent=indent, ensure_ascii=False)

    def collapse(m):
        items = [s.strip() for s in m.group(1).split(",")]
        return "[" + ", ".join(items) + "]" if len(items) <= 2 else m.group(0)

    return re.sub(r"\[\s*([^\[\]{}]*?)\s*\]", collapse, text) + "\n"


class Writer:
    def __init__(self, root: Path, dry_run: bool):
        self.root = root
        self.dry_run = dry_run

    def write(self, path: Path, content: str, label: str = "créé"):
        rel = path.relative_to(self.root).as_posix()
        print(f"      {'(dry-run) ' if self.dry_run else ''}{label} : {rel}")
        if self.dry_run:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")


    def write_bytes(self, path: Path, content: bytes, label: str = "créé"):
        rel = path.relative_to(self.root).as_posix()
        print(f"      {'(dry-run) ' if self.dry_run else ''}{label} : {rel}")
        if self.dry_run:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def png_size(path: Path):
    """Reads width/height from the PNG header (no dependency)."""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
    except OSError:
        pass
    return None


def check_pieced(png: Path):
    size = png_size(png)
    if not size:
        return
    w, h = size
    tile = w // 5
    if w % 5 != 0 or tile == 0 or h % tile != 0:
        print(f"      ⚠ {png.name} fait {w}x{h} : ça ne ressemble pas à un layout "
              f"« pieced » (5 tuiles de large). Pense à vérifier la texture.")


def check_edge(png: Path):
    """Warns if the visible strip of the _edge texture (columns 7-8, used on the top and
    on the edge of the pane) contains transparent or semi-transparent pixels."""
    try:
        from PIL import Image
    except ImportError:
        return
    img = Image.open(png).convert("RGBA")
    if img.size != (16, 16):
        print(f"      ⚠ {png.name} fait {img.size[0]}x{img.size[1]} (16x16 attendu)")
        return
    alphas = [img.getpixel((x, y))[3] for x in (7, 8) for y in range(16)]
    if not any(alphas):
        return   # fully transparent = placeholder created by --new, not painted yet
    partial = sum(1 for a in alphas if 0 < a < 255)
    empty = sum(1 for a in alphas if a == 0)
    if partial or empty:
        print(f"      ⚠ {png.name} : {empty} pixel(s) transparent(s) et {partial} semi-transparent(s) "
              f"dans la bande centrale (colonnes 7-8) → le dessus de la pane risque d'apparaître "
              f"transparent en jeu. Une texture « pane_top » d'origine est normalement opaque.")


def normalize_render_type(value):
    if not value:
        return None
    value = value.split(":")[-1]
    return f"minecraft:{value}" if value in ("translucent", "cutout") else None


def ask_render_type(label, has_pane):
    """Returns (render_type, remember). An uppercase T / C sets remember=True, meaning
    "use this answer for all the remaining images". render_type is None to skip,
    or "quit" to stop the script."""
    suffix = "  [+ pane]" if has_pane else ""
    while True:
        try:
            raw = input(f"  ▶ {label}{suffix}\n    render_type ? "
                        f"[t]ranslucent / [c]utout / [s]kip / [q]uit "
                        f"(T / C en majuscule = pour toutes les images restantes) : ").strip()
        except EOFError:
            return "quit", False
        ans = raw.lower()
        remember = raw in ("T", "C")
        if ans in ("t", "translucent"):
            return "minecraft:translucent", remember
        if ans in ("c", "cutout"):
            return "minecraft:cutout", remember
        if ans in ("s", "skip", ""):
            return None, False
        if ans in ("q", "quit"):
            return "quit", False
        print("    Réponse non reconnue (t / c / s / q).")


# --------------------------------------------------------------------------- #
# Generation
# --------------------------------------------------------------------------- #


def write_mcmeta(w: Writer, png: Path):
    path = png.with_name(png.name + ".mcmeta")
    existing = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            existing = {}
    data = {"fusion": {"type": "connecting", "layout": "pieced"}}
    # keep everything else (e.g. "animation") untouched
    data.update({k: v for k, v in existing.items() if k != "fusion"})
    if existing == data:
        return
    w.write(path, dump_json(data, indent=2), "mis à jour" if existing else "créé")


def write_cube_model(w: Writer, path: Path, ns: str, tex_id: str, render_type: str):
    data = {
        "type": "fusion:connecting",
        "parent": "minecraft:block/cube_all",
        "render_type": render_type,
        "loader": "fusion:model",
        "textures": {"all": tex_id},
    }
    w.write(path, dump_json(data))


def side_connections(pane_block: str, direction: str):
    return {
        "type": "fusion:or",
        "predicates": [{
            "type": "fusion:or",
            "predicates": [
                {
                    "type": "fusion:and",
                    "predicates": [
                        {
                            "type": "fusion:match_state",
                            "block": pane_block,
                            "properties": {direction: ["true"]},
                        },
                        {"type": "fusion:is_direction", "directions": ["bottom", "top"]},
                    ],
                },
                {
                    "type": "fusion:and",
                    "predicates": [
                        {"type": "fusion:is_same_block"},
                        {"type": "fusion:is_direction", "directions": DIAGONALS},
                    ],
                },
            ],
        }],
    }


def same_block_connections():
    return {"type": "fusion:or", "predicates": [{"type": "fusion:is_same_block"}]}


def write_pane(w: Writer, ns_dir: Path, ns: str, name: str,
               tex_id: str, edge_id: str, render_type: str, tpl_ns: str):
    models = ns_dir / "models" / "block"
    pane_id = f"{ns}:{name}_pane"

    # 1) templates: one shared set (tpl_ns), or one set per mod when tpl_ns == ns
    tpl_dir = ns_dir.parent / tpl_ns / "models" / "block" / "templates"
    for tpl_name, content in TEMPLATES.items():
        tpl_path = tpl_dir / f"{tpl_name}.json"
        if not tpl_path.exists():
            w.write(tpl_path, content)

    # 2) the 7 pane models
    for suffix, (tpl_name, direction) in PANE_MODELS.items():
        data = {
            "type": "fusion:connecting",
            "parent": f"{tpl_ns}:block/templates/{tpl_name}",
            "render_type": render_type,
            "connections": (side_connections(pane_id, direction)
                            if direction else same_block_connections()),
            "loader": "fusion:model",
            "textures": {"edge": edge_id, "pane": tex_id},
        }
        w.write(models / "panes" / f"{name}_pane_{suffix}.json", dump_json(data))

    # 3) multipart blockstate
    def m(suffix, y=None):
        apply = {"model": f"{ns}:block/panes/{name}_pane_{suffix}"}
        if y:
            apply["y"] = y
        return apply

    blockstate = {"multipart": [
        {"apply": m("post")},
        {"apply": m("side_north"), "when": {"north": "true"}},
        {"apply": m("side_east", 90), "when": {"east": "true"}},
        {"apply": m("side_south"), "when": {"south": "true"}},
        {"apply": m("side_west", 90), "when": {"west": "true"}},
        {"apply": m("noside"), "when": {"north": "false"}},
        {"apply": m("noside_alt"), "when": {"east": "false"}},
        {"apply": m("noside_alt", 90), "when": {"south": "false"}},
        {"apply": m("noside", 270), "when": {"west": "false"}},
    ]}
    w.write(ns_dir / "blockstates" / f"{name}_pane.json", dump_json(blockstate))

    # 4) pane_culling_fix (one list of targets per namespace)
    fix_path = ns_dir / "fusion" / "model_modifiers" / "blocks" / "pane_culling_fix.json"
    fix = {"pane_culling_fix": True, "targets": []}
    if fix_path.exists():
        try:
            fix.update(json.loads(fix_path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    if pane_id not in fix["targets"]:
        fix["targets"].append(pane_id)
        w.write(fix_path, dump_json(fix), "mis à jour" if fix_path.exists() else "créé")


# --------------------------------------------------------------------------- #
# --new mode: folders + transparent images
# --------------------------------------------------------------------------- #


def transparent_png(width: int, height: int) -> bytes:
    """Fully transparent RGBA PNG (no dependency)."""
    raw = (b"\x00" + b"\x00" * (width * 4)) * height

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def ask_text(prompt, pattern=r"[a-z0-9_.\-]+", allow_empty=False):
    while True:
        try:
            value = input(prompt).strip()
        except EOFError:
            return None
        if not value and allow_empty:
            return None
        if re.fullmatch(pattern, value):
            return value
        print("    Nom invalide (minuscules, chiffres, _ . - uniquement).")


def ask_yes_no(prompt, default=True):
    try:
        ans = input(f"{prompt} [{'O/n' if default else 'o/N'}] ").strip().lower()
    except EOFError:
        return False
    return default if not ans else ans in ("o", "oui", "y", "yes")


def init_assets(w: Writer, root: Path):
    """Asks for the mod + the assets, then creates the folders and the transparent images.
    Returns the mod name (or None)."""
    print("=== Création des dossiers et des images transparentes ===")
    mod = ask_text("Nom du mod (nom du dossier dans assets/) : ")
    if not mod:
        return None
    tex_dir = root / "assets" / mod / "textures" / "block"

    created = 0

    def create_images(name, has_pane):
        """Creates <name>.png (and <name>_edge.png) unless they already exist."""
        nonlocal created
        png = tex_dir / f"{name}.png"
        if png.exists():
            print(f"      déjà présent : {png.relative_to(root).as_posix()}")
        else:
            w.write_bytes(png, transparent_png(80, 16))          # pieced layout: 5 tiles
            created += 1
        if has_pane:
            edge = tex_dir / f"{name}_edge.png"
            if edge.exists():
                print(f"      déjà présent : {edge.relative_to(root).as_posix()}")
            else:
                w.write_bytes(edge, transparent_png(16, 16))
                created += 1

    while True:
        asset = ask_text("\nNom de l'asset (fichier, sans .png ; vide pour terminer) : ",
                         allow_empty=True)
        if not asset:
            break
        has_pane = ask_yes_no(f"  « {asset} » a-t-il une pane (image {asset}_edge.png) ?")
        with_colors = ask_yes_no(f"  Générer les 16 couleurs ({MC_COLORS[11]}_{asset}, "
                                 f"{MC_COLORS[0]}_{asset}, ...) à la place de « {asset} » ?",
                                 default=False)

        # with colors, only the colored variants are created (<color>_<asset>)
        names = [f"{color}_{asset}" for color in MC_COLORS] if with_colors else [asset]
        for name in names:
            create_images(name, has_pane)

    if created == 0 and not tex_dir.exists():
        tex_dir.mkdir(parents=True, exist_ok=True) if not w.dry_run else None
    print(f"\n{created} image(s) transparente(s) créée(s) dans assets/{mod}/textures/block/")
    return mod


# --------------------------------------------------------------------------- #
# --build-pieced mode: generates tiles 3 to 5 from tiles 1 and 2
# --------------------------------------------------------------------------- #

TILE = 16
TILES_TOTAL = 5


def detect_border(t1, t2):
    """Border thickness: number of rows/columns, counted from the edge, where tile 1
    differs from tile 2 (at least 75% of the pixels). Returns None if nothing clear."""
    def differs(coords):
        coords = list(coords)
        n = sum(1 for c in coords if t1.getpixel(c) != t2.getpixel(c))
        return n >= 0.75 * len(coords)

    top = 0
    while top < TILE // 2 and differs((x, top) for x in range(TILE)):
        top += 1
    left = 0
    while left < TILE // 2 and differs((left, y) for y in range(TILE)):
        left += 1
    found = [v for v in (top, left) if v > 0]
    return min(found) if found else None


def mix(t1, t2, in_mask):
    """Copy of t2, except the pixels where in_mask(x, y) is true: those come from t1."""
    out = t2.copy()
    for y in range(TILE):
        for x in range(TILE):
            if in_mask(x, y):
                out.putpixel((x, y), t1.getpixel((x, y)))
    return out


def build_pieced(w: Writer, root: Path, args):
    try:
        from PIL import Image
    except ImportError:
        sys.exit("Pillow est nécessaire pour --build-pieced : pip install pillow")

    done = 0
    for tex_dir in sorted((root / "assets").glob("*/textures/block")):
        ns = tex_dir.parent.parent.name
        if args.namespace and ns not in args.namespace:
            continue
        for png in sorted(tex_dir.rglob("*.png")):
            rel = png.relative_to(tex_dir)
            if any(part in args.ignore_dir for part in rel.parts[:-1]) or png.stem.endswith("_edge"):
                continue

            img = Image.open(png).convert("RGBA")
            width, height = img.size
            name = f"{ns}:{rel.as_posix()}"
            if width < 2 * TILE or height % TILE != 0:
                print(f"  ⚠ {name} ({width}x{height}) : il faut au moins 2 tuiles de 16x16 "
                      f"et une hauteur multiple de 16 → ignoré")
                continue

            strips = height // TILE
            if not any(img.getpixel((x, y))[3] > 0
                       for y in range(height) for x in range(2 * TILE)):
                print(f"  • {name} : tuiles 1 et 2 encore vides → ignoré")
                continue
            # already built? (tiles 3 to 5 not empty)
            already = width >= TILES_TOTAL * TILE and any(
                img.getpixel((x, y))[3] > 0
                for y in range(height) for x in range(2 * TILE, TILES_TOTAL * TILE))
            if already and not args.force:
                print(f"  • {name} : tuiles 3 à 5 déjà présentes (utilise --force pour refaire)")
                continue

            out = Image.new("RGBA", (TILES_TOTAL * TILE, height), (0, 0, 0, 0))
            thickness_used = set()
            for i in range(strips):
                y0 = i * TILE
                t1 = img.crop((0, y0, TILE, y0 + TILE))
                t2 = img.crop((TILE, y0, 2 * TILE, y0 + TILE))
                t = args.border or detect_border(t1, t2)
                if t is None:
                    t = 1
                    print(f"  ⚠ {name} : épaisseur de bordure non détectée (frame {i + 1}) → 1 px")
                thickness_used.add(t)

                tiles = [
                    t1,
                    t2,
                    mix(t1, t2, lambda x, y: x < t or x >= TILE - t),              # left + right
                    mix(t1, t2, lambda x, y: y < t or y >= TILE - t),              # top + bottom
                    mix(t1, t2, lambda x, y: x in (0, TILE - 1) and y in (0, TILE - 1)),  # 4 corners
                ]
                for k, tile in enumerate(tiles):
                    out.paste(tile, (k * TILE, y0))

            label = "+".join(map(str, sorted(thickness_used)))
            print(f"  • {name} : {strips} frame(s), bordure {label} px → {TILES_TOTAL * TILE}x{height}")
            if not w.dry_run:
                out.save(png)
            done += 1
    print(f"\n{done} texture(s) complétée(s).")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=".", help="dossier contenant assets/ (défaut : dossier courant)")
    ap.add_argument("-n", "--namespace", action="append",
                    help="ne traiter que ce namespace (répétable)")
    ap.add_argument("--ignore-dir", action="append", default=["construction"],
                    help="nom de sous-dossier à ignorer (défaut : construction ; répétable)")
    ap.add_argument("--force", action="store_true",
                    help="régénère même si le modèle / la pane existe déjà")
    ap.add_argument("--dry-run", action="store_true", help="n'écrit aucun fichier")
    ap.add_argument("--templates-namespace", default=DEFAULT_TEMPLATES_NS, metavar="NS",
                    help=f"namespace qui contient les templates de pane partagés "
                         f"(défaut : {DEFAULT_TEMPLATES_NS})")
    ap.add_argument("--local-templates", action="store_true",
                    help="un jeu de templates par mod au lieu d'un jeu partagé")
    ap.add_argument("--build-pieced", action="store_true",
                    help="génère les tuiles 3 à 5 de chaque texture à partir des 2 premières")
    ap.add_argument("--border", type=int, metavar="N",
                    help="épaisseur de bordure en px pour --build-pieced (défaut : détection auto)")
    ap.add_argument("--new", action="store_true",
                    help="crée d'abord les dossiers d'un mod et des images transparentes "
                         "(demande le nom du mod puis ceux des assets)")
    args = ap.parse_args()

    root = Path(args.root).resolve()
    assets = root / "assets"

    if args.new:
        mod = init_assets(Writer(root, args.dry_run), root)
        if not mod:
            return
        if not ask_yes_no("\nGénérer maintenant les modèles de ce mod ?"):
            return
        args.namespace = [mod]

    if not assets.is_dir():
        sys.exit(f"Dossier introuvable : {assets}\nLance le script depuis la racine du pack "
                 f"ou utilise --root.")

    w = Writer(root, args.dry_run)
    if args.build_pieced:
        print("=== Construction des tuiles 3 à 5 ===")
        build_pieced(w, root, args)
        return
    stats = {"traitées": 0, "ignorées": 0, "panes": 0}
    remembered = None   # render_type chosen with an uppercase T / C, applied to the next images

    for tex_dir in sorted(assets.glob("*/textures/block")):
        ns_dir = tex_dir.parent.parent
        ns = ns_dir.name
        if args.namespace and ns not in args.namespace:
            continue

        pngs = sorted(tex_dir.rglob("*.png"))
        print(f"\n=== {ns} ({len(pngs)} image(s)) ===")

        for png in pngs:
            rel = png.relative_to(tex_dir)
            if any(part in args.ignore_dir for part in rel.parts[:-1]):
                continue

            stem = png.stem
            if stem.endswith("_edge"):
                if not png.with_name(stem[:-5] + ".png").exists():
                    print(f"  ⚠ {rel.as_posix()} : pas d'image « {stem[:-5]}.png » associée")
                continue

            rel_noext = rel.with_suffix("").as_posix()          # e.g. construction/foo or foo
            tex_id = f"{ns}:block/{rel_noext}"
            edge_png = png.with_name(stem + "_edge.png")
            has_edge = edge_png.exists()
            edge_id = f"{ns}:block/{rel.with_name(stem + '_edge').as_posix()}"

            model_path = ns_dir / "models" / "block" / f"{rel_noext}.json"
            pane_state = ns_dir / "blockstates" / f"{stem}_pane.json"

            need_cube = args.force or not model_path.exists()
            need_pane = has_edge and (args.force or not pane_state.exists())
            if not need_cube and not need_pane:
                print(f"  • {rel.as_posix()} : déjà généré (utilise --force pour refaire)")
                stats["ignorées"] += 1
                continue

            # render_type: reuse the one from the existing model if there is one
            render_type = None
            if not need_cube:
                try:
                    render_type = normalize_render_type(
                        json.loads(model_path.read_text(encoding="utf-8")).get("render_type"))
                except (json.JSONDecodeError, OSError):
                    pass
            if render_type is None:
                if remembered:
                    render_type = remembered
                else:
                    render_type, remember = ask_render_type(f"{ns}:{rel_noext}", has_edge)
                    if remember:
                        remembered = render_type
                if render_type == "quit":
                    print("\nArrêt demandé.")
                    return _summary(stats)
                if render_type is None:
                    print("      ignoré.")
                    stats["ignorées"] += 1
                    continue

            print(f"  • {rel.as_posix()}  →  {render_type.split(':')[1]}")
            check_pieced(png)
            if has_edge:
                check_edge(edge_png)
            write_mcmeta(w, png)
            if need_cube:
                write_cube_model(w, model_path, ns, tex_id, render_type)
            if need_pane:
                tpl_ns = ns if args.local_templates else args.templates_namespace
                write_pane(w, ns_dir, ns, stem, tex_id, edge_id, render_type, tpl_ns)
                stats["panes"] += 1
            stats["traitées"] += 1

    _summary(stats)


def _summary(stats):
    print(f"\nTerminé : {stats['traitées']} image(s) traitée(s), "
          f"{stats['panes']} pane(s), {stats['ignorées']} ignorée(s).")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrompu.")
