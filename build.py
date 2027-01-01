"""Windows x64. Run in a clean venv with requirements.txt and PyInstaller 6.16."""
from importlib import metadata
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile, ZIP_DEFLATED

base = Path(__file__).resolve().parent
output = base / 'dist'
target = output / 'F07Hub'
if target.exists():
    sys.exit('dist/F07Hub already exists. Move it aside before building.')
subprocess.run([sys.executable, '-m', 'PyInstaller', '--onedir', '--windowed',
                '--noupx', '--name', 'F07Hub', '--paths', 'app',
                '--collect-binaries', 'onnxruntime', '--hidden-import', 'PIL._tkinter_finder',
                '--exclude-module', 'onnxruntime.tools', '--exclude-module', 'onnxruntime.quantization',
                'app/f07_hub.py'], cwd=base, check=True)
(target / 'F07').mkdir()
for name in ('F07/f07_ruler.dll', 'F07/calibration.json', 'F07/W01_6-2_Wang_S3_solo_v1.json', 'README.md'):
    shutil.copyfile(base/name, target/name)

licenses = target / '_internal/licenses'
licenses.mkdir(parents=True, exist_ok=True)
shutil.copyfile(base/'native/LICENSE', licenses/'ruler-core.txt')
shutil.copyfile(Path(sys.base_prefix)/'LICENSE.txt', licenses/'Python.txt')
for name in ('numpy', 'opencv-python', 'Pillow', 'onnxruntime', 'PyInstaller'):
    dist = metadata.distribution(name)
    for item in dist.files:
        if item.name.lower().startswith(('license','thirdpartynotice','copying')):
            shutil.copyfile(item.locate(), licenses / (name + '-' + item.name))

archive = output / 'F07-Windows-x64.zip'
with ZipFile(archive, 'w', ZIP_DEFLATED, compresslevel=6) as z:
    for path in sorted(target.rglob('*')):
        if path.is_file():
            z.write(path, path.relative_to(output))
print(archive, archive.stat().st_size)
