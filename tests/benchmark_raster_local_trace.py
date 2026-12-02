"""Run a repeatable 1000 × 1000 seeded trace through the public CLI."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from PIL import Image, ImageDraw
from shapely.geometry import LineString


def main():
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'raster-local-trace.py'
    with TemporaryDirectory(prefix='trace-se2-') as tmp:
        directory = Path(tmp)
        source = directory / 'crossings.png'
        image = Image.new('L', (1000, 1000), 244)
        draw = ImageDraw.Draw(image)
        draw.line([(19, 491), (980, 491)], fill=38, width=3)
        for x in range(300, 701, 37):
            draw.line([(x - 110, 380), (x + 110, 590)], fill=51, width=2)
        image.save(source)
        outputs = [directory / 'first', directory / 'second']
        wall, cli = [], []
        for output in outputs:
            start = time.perf_counter()
            result = subprocess.run(
                [sys.executable, str(script), str(source), str(output), '--bounds', '0', '0', '1000', '1000',
                 '--start', '22', '491', '--end', '977', '491', '--snap', '0'],
                capture_output=True, check=True, encoding='utf-8',
            )
            wall.append(time.perf_counter() - start)
            cli.append(json.loads(result.stdout)['cli_seconds'])
        files = sorted(path.name for path in outputs[0].iterdir())
        assert files == sorted(path.name for path in outputs[1].iterdir())
        for name in files:
            assert (outputs[0] / name).read_bytes() == (outputs[1] / name).read_bytes(), name
        candidate, = json.loads((outputs[0] / 'candidates.json').read_bytes())['paths']
        expected = LineString([(22, 491), (977, 491)])
        deviation = LineString(candidate['geometry']['coordinates']).hausdorff_distance(expected)
        assert deviation <= 1.0
        print(json.dumps({'dimensions': [1000, 1000], 'cli_seconds': cli, 'wall_seconds': wall,
                          'max_deviation_pixels': deviation, 'byte_identical_files': files}))


if __name__ == '__main__':
    main()
