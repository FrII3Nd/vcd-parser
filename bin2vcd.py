#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bin2vcd.py — конвертер дампа памяти (elib::vcd) в формат VCD для GTKWave.

Формат входного .bin
====================
Дамп представляет собой массив структур `elib::vcd::VcdNote`, записанных в
кольцевой буфер (etl::circular_buffer) на целевом устройстве:

    #pragma pack(4)
    struct VcdNote {
        uint64_t time;      // метка времени (SteadyClock::now().time_since_epoch())
        uint32_t signals;   // битовая маска 32 сигналов VCD_SIGNAL_1..31
    };                      // sizeof == 16, alignment 4 -> 12 байт данных + 4 байта padding

Итог: каждая запись занимает ровно 16 байт. Порядок байт по умолчанию little-endian
(типично для ARM/Cortex-M). Padding-байты игнорируются.

Каждая запись означает: «в момент `time` установилась маска `signals`».
Сигналы меняются только по фронтам set()/clear(), поэтому между записями
состояние постоянно.

Выходной VCD
=============
* 32 сигнала wire[0..31], значения 0/1.
* Время нормализуется: первая запись -> 0, далее дельты (по умолчанию в
  единицах 1ps; масштаб задаётся флагом --timescale).
* Опция --reset-zero: считать, что при reset() currentSignals=0, но заметка
  не пушится; если после сброса первая видимая маска не нулевая, можно
  добавить начальное состояние (флаг --initial-zero).

Примеры
-------
    python3 bin2vcd.py dump.bin -o dump.vcd
    python3 bin2vcd.py dump.bin -o dump.vcd --names clk,mosi,miso,cs
    python3 bin2vcd.py dump.bin --swap-bytes            # big-endian дамп
    python3 bin2vcd.py dump.bin --stride 12             # без padding
    python3 bin2vcd.py dump.bin --skip 4                # смещение начала данных
    python3 bin2vcd.py dump.bin --timescale 1ns         # тик = 1 нс
"""

import argparse
import re
import struct
import sys

NOTE_SIZE_DEFAULT = 16          # sizeof(VcdNote) при #pragma pack(4)
NUM_SIGNALS = 32

# Идентификаторы переменных в VCD: печатаемые символы '!' (0x21) ... '~' (0x7e)
def ident(index):
    """Возвращает корректный одно/многобуквенный VCD ident для индекса."""
    chars = [chr(0x21 + (index % 94))]
    n = index // 94
    while n > 0:
        chars.append(chr(0x21 + ((n - 1) % 94)))
        n = (n - 1) // 94
    return "".join(chars)


def parse_names_arg(spec):
    """--names clk,rst,'my sig',... ; кавычки поддерживаются для имён с пробелами."""
    if not spec:
        return None
    names = []
    for tok in re.findall(r"'([^']*)'|\"([^\"]*)\"|([^,]+)", spec):
        t = (tok[0] or tok[1] or tok[2]).strip()
        if t:
            names.append(t)
    return names


def sanitize(name):
    """Имя переменной в VCD не должно содержать пробелов и управляющих символов."""
    return re.sub(r"[\s!#./\[\]{}()<>@:%~^&*|?+=]", "_", name)


def read_notes(path, stride, offset, fmt, record_size):
    notes = []
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < offset:
        raise ValueError("файл короче заданного смещения --offset (%d)" % offset)
    pos = offset
    total = len(data)
    tail = 0
    while pos + record_size <= total:
        raw = data[pos:pos + stride]
        try:
            fields = struct.unpack_from(fmt, raw, 0)
        except struct.error:
            break
        notes.append(fields)
        pos += stride
    if total - pos:
        tail = total - pos
    return notes, tail


def main():
    ap = argparse.ArgumentParser(
        description="Конвертер дампа elib::vcd (binary) -> VCD для GTKWave")
    ap.add_argument("input", help="входной .bin (дамп памяти)")
    ap.add_argument("-o", "--output", default=None,
                    help="выходной .vcd (по умолчанию: input с расширением .vcd)")
    ap.add_argument("--timescale", default="1ps",
                    help="масштаб времени VCD (по умолчанию 1ps)")
    ap.add_argument("--swap-bytes", action="store_true",
                    help="big-endian дамп (поменять порядок байт)")
    ap.add_argument("--stride", type=int, default=None,
                    help="шаг записи в байтах (по умолчанию 16; например 12 если нет padding)")
    ap.add_argument("--offset", type=int, default=0,
                    help="смещение начала первой записи в файле, байт")
    ap.add_argument("--size", type=int, default=None,
                    help="принудительный размер поля time: 4 или 8 (по умолчанию 8)")
    ap.add_argument("--names", default=None,
                    help="имена сигналов через запятую (до 32), напр.: clk,mosi,'en high'")
    ap.add_argument("--prefix", default="sig",
                    help="префикс автоимён (по умолчанию sig -> sig0..sig31)")
    ap.add_argument("--initial-zero", action="store_true",
                    help="добавить в начало все нули (учёт VcdLogger::reset())")
    ap.add_argument("--delta", action="store_true",
                    help="записывать только изменившиеся сигналы (меньше файл)")
    args = ap.parse_args()

    time_size = args.size if args.size else 8
    if time_size not in (4, 8):
        ap.error("--size должен быть 4 или 8")

    # Формат записи: time(uint) + signals(uint32) + padding до stride
    endian = ">" if args.swap_bytes else "<"
    t_code = {4: "I", 8: "Q"}[time_size]
    #Pack: time, signals, затем паддинг как байты
    min_rec = time_size + 4
    stride = args.stride if args.stride is not None else max(min_rec, NOTE_SIZE_DEFAULT)
    if stride < min_rec:
        ap.error("--stride (%d) меньше минимального размера записи (%d)" % (stride, min_rec))
    pad = stride - min_rec
    fmt = "%s%sI%s" % (endian, t_code, ("%ds" % pad) if pad else "")

    notes, tail = read_notes(args.input, stride, args.offset, fmt, min_rec)
    if tail:
        print("Предупреждение: %d байт в хвосте не образуют полную запись "
              "(возможно, кольцо перезаписано или неверный --stride/--offset)."
              % tail, file=sys.stderr)
    if not notes:
        print("Не найдено ни одной записи.", file=sys.stderr)
        sys.exit(1)

    times = [n[0] for n in notes]
    masks = [n[1] & 0xFFFFFFFF for n in notes]

    # Проверка монотонности (кольцевой буфер может быть вычитан «сквозь» оборачивание)
    wrapped = sum(1 for i in range(1, len(times)) if times[i] < times[i - 1])
    if wrapped:
        print("Предупреждение: время немонотонно в %d местах — возможно, дамп "
              "начинается не с головы кольца или счётчик переполнялся." % wrapped,
              file=sys.stderr)

    t0 = times[0]

    out_path = args.output
    if out_path is None:
        out_path = re.sub(r"\.bin$", "", args.input, flags=re.IGNORECASE) + ".vcd"

    names = parse_names_arg(args.names) or []
    names += ["%s%d" % (args.prefix, i) for i in range(len(names), NUM_SIGNALS)]
    names = [sanitize(n) for n in names[:NUM_SIGNALS]]

    idents = [ident(i) for i in range(NUM_SIGNALS)]

    with open(out_path, "w") as f:
        f.write("$date\n    %s\n$end\n" % _now_str())
        f.write("$version\n    bin2vcd (elib::vcd converter)\n$end\n")
        f.write("$timescale %s $end\n" % args.timescale)
        f.write("\n")
        f.write("$scope module dump $end\n")
        for nm, idc in zip(names, idents):
            f.write("$var wire 1 %s %s $end\n" % (idc, nm))
        f.write("$upscope $end\n")
        f.write("$enddefinitions $end\n\n")

        prev = [0] * NUM_SIGNALS
        first = [True]

        def write_state(t, mask):
            bits = [(mask >> b) & 1 for b in range(NUM_SIGNALS)]
            f.write("#%d\n" % t)
            for b in range(NUM_SIGNALS):
                # в первой точке всегда пишем полное состояние,
                # дальше при --delta только фронты
                if args.delta and bits[b] == prev[b] and not first[0]:
                    continue
                f.write("%d%s\n" % (bits[b], idents[b]))
            for b in range(NUM_SIGNALS):
                prev[b] = bits[b]
            first[0] = False

        if args.initial_zero:
            write_state(0, 0)
        for t, m in zip(times, masks):
            dt = t - t0
            if dt < 0:
                dt = 0  # защита от остаточной немонотонности
            write_state(dt, m)

    print("Записано %d записей -> %s" % (len(notes), out_path))
    print("Откройте в GTKWave: gtkwave %s" % out_path)


def _now_str():
    import datetime
    return datetime.datetime.now().strftime("%a %b %d %H:%M:%S %Y")


if __name__ == "__main__":
    main()
