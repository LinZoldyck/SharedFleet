"""Génère le logo et les icônes SVG de SharedFleet dans app/static/brand/.

    python tools/logo/generer_logo.py      puis      node tools/logo/rendre_icones.js

Logo « Trio » : trois véhicules de profil, de la citadine à l'utilitaire, décalés en profondeur (le plus proche est
le plus bas et passe devant). Onglet (16-32 px) : deux véhicules seulement, sans détails, pour rester lisible.
Silhouettes dessinées dans un repère de 46 x 22 (avant à droite, sol à y = 17,5) ; un liseré couleur tuile détache
les véhicules qui se chevauchent.
"""
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / "app" / "static" / "brand"
TILE, WHITE, INK, ACCENT = "#4f46e5", "#ffffff", "#0f172a", "#6366f1"

VEHICLES = {
    # citadine : toit court, lunette arrière inclinée, capot plongeant
    "car": dict(body="M3 16 V11.5 Q3 9.5 5 9 L10.5 8 Q13 3.5 18 3.2 H24 Q28 3.2 31 7.5 L33 9 L40 10 Q43.5 10.6 43.5 13.4 V16 Q43.5 17.5 42 17.5 H4.5 Q3 17.5 3 16 Z",
                glass="M12.6 8.4 Q14.6 5 18.2 4.9 H23.6 Q26.6 4.9 28.9 8.4 Z M20.6 4.9 V8.4", wheels=((12, 17.5, 4.1), (35, 17.5, 4.1))),
    # SUV : haut, carré, hayon droit
    "suv": dict(body="M2 16 V6.5 Q2 3 5.5 3 H27.5 Q30 3 31.6 5.2 L34.6 9.4 L41 10.4 Q44.5 11 44.5 14 V16 Q44.5 17.5 43 17.5 H3.5 Q2 17.5 2 16 Z",
                glass="M5.5 9.3 V6.2 Q5.5 5 6.7 5 H27 Q28.8 5 29.8 6.6 L31.6 9.3 Z M15 5 V9.3 M23 5 V9.3", wheels=((11.5, 17.5, 4.7), (36, 17.5, 4.7))),
    # utilitaire : caisse haute, cabine avancée
    "van": dict(body="M2 16 V4 Q2 1 5 1 H30.5 L38.5 9.2 H41.5 Q45.5 9.2 45.5 13.2 V16 Q45.5 17.5 44 17.5 H3.5 Q2 17.5 2 16 Z",
                glass="M32.3 3.2 L37.2 9.2 H32.3 Z", wheels=((11.5, 17.5, 4.6), (37.5, 17.5, 4.6))),
}


def vehicle(kind, x, y, scale, halo=2.6, detail=True):
    """Silhouette blanche ; un liseré couleur tuile la détache des véhicules qu'elle chevauche."""
    v = VEHICLES[kind]
    glass = f'<path d="{v["glass"]}" fill="{TILE}" stroke="{TILE}" stroke-width="1" stroke-linejoin="round"/>' if detail else ""
    wheels = "".join(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{WHITE}" stroke="{TILE}" stroke-width="2.2"/>'
                     + (f'<circle cx="{cx}" cy="{cy}" r="{r * .36:.2f}" fill="{TILE}"/>' if detail else "") for cx, cy, r in v["wheels"])
    return (f'<g transform="translate({x} {y}) scale({scale})">'
            f'<path d="{v["body"]}" fill="{WHITE}" stroke="{TILE}" stroke-width="{halo / scale:.2f}" stroke-linejoin="round" paint-order="stroke"/>'
            f'{glass}{wheels}</g>')


def tile(content, rx=15):
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="{rx}" fill="{TILE}"/>{content}</svg>'



def group(content: str, scale: float) -> str:
    """Agrandit une composition autour du centre de la tuile."""
    return f'<g transform="translate(32 32) scale({scale}) translate(-32 -32)">{content}</g>'


TRIO = group(vehicle("van", 25, 15.5, 0.70) + vehicle("suv", 15, 25.5, 0.62) + vehicle("car", 5, 36.5, 0.54), 1.08)
DUO_SMALL = group(vehicle("van", 19, 15, 0.92, detail=False) + vehicle("car", 1.5, 28, 0.78, detail=False), 1.04)
WORDMARK = ('<text x="78" y="43" font-family="Inter, \'Segoe UI\', system-ui, -apple-system, Roboto, sans-serif" '
            'font-size="32" font-weight="700" letter-spacing="-0.5"><tspan fill="{ink}">Shared</tspan>'
            f'<tspan fill="{ACCENT}">Fleet</tspan></text>')


def svg(view: str, body: str, label: bool = True) -> str:
    title = '<title>SharedFleet</title>' if label else ""
    aria = ' role="img" aria-label="SharedFleet"' if label else ""
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{view}"{aria}>{title}{body}</svg>\n'


FILES = {
    "logo-mark.svg": svg("0 0 64 64", f'<rect width="64" height="64" rx="15" fill="{TILE}"/>{TRIO}'),
    "logo.svg": svg("0 0 300 64", f'<rect width="64" height="64" rx="15" fill="{TILE}"/>{TRIO}' + WORDMARK.format(ink=INK)),
    "logo-dark.svg": svg("0 0 300 64", f'<rect width="64" height="64" rx="15" fill="{TILE}"/>{TRIO}' + WORDMARK.format(ink=WHITE)),
    "favicon.svg": svg("0 0 64 64", f'<rect width="64" height="64" rx="14" fill="{TILE}"/>{DUO_SMALL}', label=False),
    # écran d'accueil : fond carré plein (le téléphone arrondit lui-même), dessin dans la zone sûre de 80 %
    "app-icon.svg": svg("0 0 64 64", f'<rect width="64" height="64" fill="{TILE}"/>{group(TRIO, 0.84)}', label=False),
}

if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for name, content in FILES.items():
        (OUT / name).write_text(content)
        print("écrit", OUT / name)
