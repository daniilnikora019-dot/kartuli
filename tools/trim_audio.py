# -*- coding: utf-8 -*-
"""Убирает тишину по краям озвучки: синтезатор пишет до слова ~0,2 с паузы, после - ~0,8 с.

Без пережатия: mp3 состоит из самостоятельных кадров по 24 мс, лишние кадры
просто выбрасываются, оставшиеся переносятся байт в байт. Кадр может хранить
часть своих данных в предыдущих (bit reservoir) - их тоже оставляем, иначе
портится начало слова. Перед речью остаётся 35-100 мс, после - около 120 мс. Повторный запуск уже обрезанное не трогает.

  python3 tools/trim_audio.py audio            все mp3 в папке (параллельно)
  python3 tools/trim_audio.py a.mp3 b.mp3      отдельные файлы
Новую озвучку обрезают сами tts_generate.py всех тренажёров. Нужен ffmpeg.
"""
import array, os, shutil, subprocess, sys
from concurrent.futures import ProcessPoolExecutor

FFMPEG = shutil.which('ffmpeg') or '/opt/homebrew/bin/ffmpeg'
LEAD_MS, TAIL_MS = 30, 120
LEVEL = 0.008                    # доля от пика: ниже - тишина; тихие «с», «ф», «х» заметно громче
BR = {3: (0,32,40,48,56,64,80,96,112,128,160,192,224,256,320), 2: (0,8,16,24,32,40,48,56,64,80,96,112,128,144,160)}
SR = {3: (44100,48000,32000), 2: (22050,24000,16000), 0: (11025,12000,8000)}


def frames(b):
    """Кадры MPEG Layer III: [(начало, длина)], отсчётов в кадре, частота."""
    p, out, spf, rate = 0, [], 0, 0
    if b[:3] == b'ID3':
        p = 10 + (b[6] << 21 | b[7] << 14 | b[8] << 7 | b[9])
    while p + 4 <= len(b):
        ver, layer, bi, si = b[p+1] >> 3 & 3, b[p+1] >> 1 & 3, b[p+2] >> 4, b[p+2] >> 2 & 3
        if b[p] != 0xFF or b[p+1] & 0xE0 != 0xE0 or layer != 1 or ver == 1 or bi in (0, 15) or si == 3:
            break                                   # хвостовые метки
        rate = SR[ver][si]; spf = 1152 if ver == 3 else 576
        n = spf // 8 * BR[3 if ver == 3 else 2][bi] * 1000 // rate + (b[p+2] >> 1 & 1)
        if p + n > len(b): break
        out.append((p, n)); p += n
    return out, spf, rate


def whole_from(b, fr, i):
    """С какого кадра начинать, чтобы кадр i и следующие декодировались целиком."""
    first = i
    for k in range(i, min(i + 4, len(fr))):
        h = fr[k][0]; v1 = b[h+1] >> 3 & 3 == 3; side = h + 4 + (0 if b[h+1] & 1 else 2)
        need = (b[side] << 1 | b[side+1] >> 7) if v1 else b[side]      # сколько байт занято раньше
        j = k
        while need > 0 and j > 0:
            j -= 1; h2, n2 = fr[j]
            mono = b[h2+3] >> 6 == 3
            need -= n2 - 4 - (0 if b[h2+1] & 1 else 2) - ((17 if mono else 32) if v1 else (9 if mono else 17))
        first = min(first, j)
    return first


def pcm(b, rate):
    r = subprocess.run([FFMPEG, '-v', 'error', '-flags2', '-skip_manual', '-f', 'mp3', '-i', '-', '-ac', '1', '-ar', str(rate),
                        '-f', 's16le', '-'], input=b, capture_output=True).stdout
    return array.array('h', r[:len(r) // 2 * 2])


def edges(a):
    """Первый и последний отсчёт речи."""
    top = max(max(a), -min(a)) if a else 0
    if top < 200: return None
    th = top * LEVEL
    return (next(i for i, x in enumerate(a) if x > th or x < -th),
            len(a) - next(i for i, x in enumerate(reversed(a)) if x > th or x < -th))


def trim_bytes(b):
    return trim_info(b)[0]


def trim_info(b):
    """Обрезанный файл, сколько кадров снято спереди, исходный звук, границы речи, кадр, частота."""
    fr, spf, rate = frames(b)
    if fr and (b'Xing' in b[fr[0][0]:sum(fr[0])] or b'Info' in b[fr[0][0]:sum(fr[0])]):
        fr = fr[1:]                                 # служебный кадр: длина в нём станет неверной
    if len(fr) < 6: return b, 0, None, None, spf, rate
    body = b''.join(b[p:p+n] for p, n in fr)
    a = pcm(body, rate); e = edges(a)
    if not e: return b, 0, a, None, spf, rate
    first = max(0, (e[0] - rate * LEAD_MS // 1000) // spf)
    first = min(first, whole_from(b, fr, max(0, e[0] // spf - 1)))     # -1: соседние кадры звучат внахлёст
    last = min(len(fr), (e[1] + rate * TAIL_MS // 1000) // spf + 1)
    if first < 1 and len(fr) - last < 2: return b, 0, a, e, spf, rate
    return b''.join(b[p:p+n] for p, n in fr[first:last]), first, a, e, spf, rate


def trim_file(path):
    b = open(path, 'rb').read()
    new = trim_bytes(b)
    if new != b:
        with open(path + '.tmp', 'wb') as f: f.write(new)
        os.replace(path + '.tmp', path)
    return len(b), len(new)


def main():
    todo = []
    for x in sys.argv[1:]:
        if os.path.isdir(x):
            todo += [os.path.join(d, f) for d, _, fs in os.walk(x) for f in fs if f.endswith('.mp3')]
        else: todo.append(x)
    if not todo: sys.exit(__doc__)
    with ProcessPoolExecutor() as ex:
        r = list(ex.map(trim_file, todo, chunksize=32))
    print(f'файлов {len(r)}, обрезано {sum(a != b for a, b in r)}, было {sum(a for a, _ in r)/1e6:.0f} МБ, стало {sum(b for _, b in r)/1e6:.0f} МБ')


if __name__ == '__main__':
    main()
