"""Render the city market prices as a Discord attachment."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


@dataclass(frozen=True)
class OddsRow:
    temperature: str
    volume: str
    probability: str
    yes: str
    no: str
    exceeded: bool

    def text(self) -> str:
        status = " (dépassée)" if self.exceeded else ""
        return (f"{self.temperature}{status} · Vol. {self.volume} · {self.probability} · "
                f"🟢 OUI {self.yes} · 🔴 NON {self.no}")


@lru_cache(maxsize=10)
def _font(size, bold=False):
    name = "Barlow-SemiBold.ttf" if bold else "Barlow-Regular.ttf"
    return ImageFont.truetype(str(Path(__file__).with_name("fonts") / name), size)


@lru_cache(maxsize=12)
def render_odds_table(rows: tuple[OddsRow, ...]) -> tuple[str, bytes]:
    width, header, row_height = 740, 56, 64
    image = Image.new("RGB", (width, header + row_height * len(rows)), "#FFFFFF")
    draw = ImageDraw.Draw(image)
    ink, muted = "#202631", "#596675"
    green, red = "#06773C", "#BD343D"
    draw.rectangle((0, 0, width, header), fill="#F4F6F8")
    draw.text((16, header // 2), "Température", anchor="lm", fill=ink, font=_font(23, True))
    for x, title, color in [(321, "Cote", ink), (482, "Acheter OUI", green), (651, "Acheter NON", red)]:
        draw.text((x, header // 2), title, anchor="mm", fill=color, font=_font(22, True))

    for i, row in enumerate(rows):
        top = header + i * row_height
        center = top + row_height // 2
        draw.line((16, top, width - 16, top), fill="#DDE2E7", width=1)
        draw.text((16, top + 18), row.temperature, anchor="lm", fill=ink, font=_font(25, True))
        volume_line = f"Vol. {row.volume}"
        if row.exceeded:
            volume_line += " · dépassée"
        draw.text((16, top + 46), volume_line, anchor="lm", fill=muted, font=_font(18))
        draw.text((321, center), row.probability, anchor="mm", fill=muted if row.probability in ("<1%", "—") else ink, font=_font(32, True))
        for x, price, fg, bg in [(482, row.yes, green, "#E4F3E9"), (651, row.no, red, "#FBEAEC")]:
            draw.rounded_rectangle((x - 76, top + 9, x + 76, top + row_height - 9), radius=10, fill=bg)
            draw.text((x, center), price, anchor="mm", fill=fg, font=_font(27, True))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    content = buffer.getvalue()
    return f"cotes-{sha256(content).hexdigest()[:20]}.png", content
