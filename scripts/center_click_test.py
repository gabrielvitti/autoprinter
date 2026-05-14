import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.liene_bot.vision import find_template_on_screen, bbox_center
from src.liene_bot import ui


def main() -> int:
    template_path = Path(__file__).resolve().parents[1] / "templates" / "main" / "center.png"
    template_path = template_path.resolve()
    if not template_path.exists():
        print(f"center.png not found: {template_path}")
        return 1

    for i in range(10):
        match = find_template_on_screen(str(template_path), threshold=0.6)
        if match:
            point = bbox_center(match.bbox)
            print(f"[{i+1}/10] Found center.png at {match.bbox} -> click {point}")
            ui.click_point(point)
        else:
            print(f"[{i+1}/10] center.png not found")
        time.sleep(1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
