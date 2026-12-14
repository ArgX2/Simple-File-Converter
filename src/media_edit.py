import os
import re
import subprocess
from pathlib import Path

import imageio_ffmpeg
import pymupdf
from PIL import Image, ImageOps

from engine import FLAGS, IMAGES, check, rgb, run_ffmpeg
from i18n import tr


def text_pdf(src, dst, cancel):
    raw = src.read_bytes()
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        text = raw.decode('utf-16')
    else:
        try:
            text = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw.decode('cp949')
    if not text or '\0' in text:
        raise ValueError(tr('지원하지 않는 파일 형식입니다.'))
    font = pymupdf.Font(fontfile=str(Path(os.environ['WINDIR']) / 'Fonts/malgun.ttf'))
    with pymupdf.open() as pdf:
        y = 820
        for line in text.expandtabs(4).splitlines():
            check(cancel)
            start = 0
            while True:
                if y > 790:
                    page = pdf.new_page()
                    writer = pymupdf.TextWriter(page.rect)
                    y = 60
                width = 0
                end = start
                while end < len(line):
                    width += font.glyph_advance(ord(line[end])) * 11
                    if width > 495:
                        break
                    end += 1
                if end > start:
                    writer.append((50, y), line[start:end], font=font, fontsize=11)
                y += 17
                if y > 790:
                    writer.write_text(page)
                if end == len(line):
                    break
                start = end
        if y <= 790:
            writer.write_text(page)
        pdf.subset_fonts()
        pdf.save(dst, deflate=True, garbage=4)


def probe(path):
    ext = path.suffix.lower()[1:]
    if ext in IMAGES:
        with Image.open(path) as im:
            size = ImageOps.exif_transpose(im).size
            if not getattr(im, 'is_animated', False):
                return size, 0, False, 0
    info = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-hide_banner', '-i', str(path)],
                          capture_output=True, creationflags=FLAGS, timeout=20).stderr.decode(errors='replace')
    duration = re.search(r'Duration: (\d+):(\d+):([\d.]+)', info)
    dims = re.search(r'Video: .*? ([1-9]\d*)x([1-9]\d*)', info)
    fps = re.search(r'([\d.]+) fps', info)
    if not duration or not dims:
        raise ValueError(tr('읽을 수 없는 영상 또는 음성 파일입니다.'))
    size = tuple(map(int, dims.groups()))
    if re.search(r'rotation of -?(90|270)\.', info):
        size = size[::-1]
    h, m, s = map(float, duration.groups())
    return size, h*3600 + m*60 + s, 'Audio:' in info, float(fps[1]) if fps else 0


def render(src, dst, opt, cancel, progress):
    x, y, w, h = opt['crop']
    size = opt['size']
    limit = opt['limit']
    fmt = dst.suffix[1:]
    quality = opt['quality']
    if not opt['duration']:
        with Image.open(src) as original:
            im = ImageOps.exif_transpose(original).convert('RGBA').crop((x, y, x+w, y+h))
        im = im.resize(size, Image.Resampling.LANCZOS)
        if not opt['alpha'] or fmt in ('jpg', 'jpeg', 'bmp'):
            im = rgb(im)
        for q in range(quality, 0, -4):
            check(cancel)
            frame = im
            if fmt == 'gif' or (fmt == 'png' and limit and q < quality):
                frame = im.quantize(max(4, int(opt['colors'] * q / 100)))
            frame.save(dst, quality=q, optimize=True)
            if not limit or dst.stat().st_size <= limit:
                return
            if fmt not in ('gif', 'png', 'jpg', 'jpeg', 'webp'):
                break
    else:
        duration = opt['duration']
        args = ['-ss', str(opt['start']), '-i', str(src), '-t', str(duration)]
        vf = f'crop={w}:{h}:{x}:{y}:exact=1,scale={size[0]}:{size[1]}:flags=lanczos,setsar=1'
        if opt['fps']:
            vf += f",fps={opt['fps']}"
        audio = opt['audio'] and fmt != 'gif'
        rate = int(limit * 7.84 / duration) - (128000 if audio else 0)
        for attempt in range(5):
            check(cancel)
            if fmt == 'gif':
                colors = max(4, int(opt['colors'] * quality / 100) >> attempt)
                filters = vf + f",split[a][b];[a]palettegen=max_colors={colors}:reserve_transparent={int(opt['alpha'])}[p];[b][p]paletteuse"
                run_ffmpeg(args + ['-filter_complex', filters, '-an', '-loop', '0', str(dst)], cancel)
            else:
                web = fmt == 'webm'
                codec = {'webm':'libvpx-vp9', 'wmv':'wmv2', 'mpg':'mpeg2video', 'mpeg':'mpeg2video'}.get(fmt, 'libx264')
                base = args + ['-vf', vf + ',pad=ceil(iw/2)*2:ceil(ih/2)*2', '-pix_fmt', 'yuv420p', '-c:v', codec]
                if limit:
                    if rate < 1000:
                        break
                    base += ['-b:v', str(rate)]
                    if codec in ('libx264', 'libvpx-vp9'):
                        base += ['-passlogfile', str(dst.parent / 'stats')]
                        progress('1 / 2')
                        run_ffmpeg(base + ['-an', '-pass', '1', '-f', 'null', os.devnull], cancel)
                        progress('2 / 2')
                        base += ['-pass', '2']
                elif codec in ('libx264', 'libvpx-vp9'):
                    base += ['-crf', str(round(45-quality*.32))]
                    if web:
                        base += ['-b:v', '0']
                else:
                    base += ['-q:v', str(max(2, 31-quality*29//100))]
                if audio:
                    ac = {'webm':'libopus', 'wmv':'wmav2', 'avi':'libmp3lame', 'mpg':'mp2', 'mpeg':'mp2'}.get(fmt, 'aac')
                    base += ['-c:a', ac, '-b:a', '128k']
                else:
                    base += ['-an']
                run_ffmpeg(base + [str(dst)], cancel)
            actual = dst.stat().st_size
            if not limit or actual <= limit:
                return
            rate = int(rate * limit / actual * .94)
    raise ValueError(tr('목표 용량을 초과했습니다. 해상도를 낮춰 주세요.'))

