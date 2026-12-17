import importlib
import subprocess
import sys
from common import BASE, find_ffmpeg

PACKAGES = ('requests', 'curl_cffi', 'gmssl', 'selenium', 'bs4', 'tkinter')


def check():
    missing = []
    for name in PACKAGES:
        try:
            importlib.import_module(name)
        except (ImportError, OSError):
            missing.append(name)
    if missing:
        print('缺少依赖: ' + ', '.join(missing) + '；请运行 安装依赖.bat')
        return 1
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        print('未找到 ffmpeg，请检查程序目录中的 ffmpeg 文件夹')
        return 1
    try:
        result = subprocess.run([ffmpeg, '-version'], capture_output=True, timeout=10,
                                creationflags=0x08000000 if sys.platform == 'win32' else 0)
        if result.returncode:
            raise OSError('ffmpeg 无法正常运行')
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f'ffmpeg 检查失败: {exc}')
        return 1
    print('依赖检查通过，ffmpeg 可用。')
    return 0


if __name__ == '__main__':
    if '--install' in sys.argv:
        sys.exit(subprocess.call([sys.executable, '-m', 'pip', 'install', '-r', str(BASE / 'requirements.txt')]))
    sys.exit(check())
