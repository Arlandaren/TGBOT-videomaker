"""Выравнивание слов по звуку (wav2vec2 + CTC). Запускается ОТДЕЛЬНЫМ процессом.

    <python окружения выравнивания> align_worker.py audio.wav words.json out.json MODEL

Файл самодостаточен: ни `src`, ни pydantic — у него своё окружение с torch
(`ALIGN_PYTHON`, см. `align.py`), которого нет у воркера. Так torch не живёт в
памяти воркера и не спорит с его зависимостями, а сбой здесь — это код возврата,
а не упавшая задача.

Вход `words.json` — список текстов слов по порядку. Выход — список той же
длины: `[start, end, score]` в секундах или `null`, если в слове нет ни одной
буквы из словаря модели (цифры, латиница в русской речи).
"""

from __future__ import annotations

import json
import sys
import wave

import numpy as np

WINDOW = 30.0  # с звука на один проход модели: память не растёт с длиной ролика


def read_wav(path: str) -> np.ndarray:
    with wave.open(path, "rb") as f:
        if f.getframerate() != 16000 or f.getsampwidth() != 2:
            raise ValueError("нужен wav 16 кГц PCM16")
        raw = f.readframes(f.getnframes())
        channels = f.getnchannels()
    audio = np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        audio = audio[: len(audio) // channels * channels].reshape(-1, channels).mean(axis=1)
    return audio


# Буквы соседних кириллических письменностей — ближайшим звуком модели: место
# слова во времени от этого не страдает, а без них таджикское слово «ҳамаша»
# выравнивалось бы по трём буквам из шести.
KIN = str.maketrans({"ё": "е", "ҳ": "х", "қ": "к", "ғ": "г", "ҷ": "ж", "ӣ": "и", "ӯ": "у",
                     "ў": "у", "ә": "а", "ө": "о", "ү": "у", "ұ": "у", "ң": "н", "і": "и",
                     "һ": "х", "є": "е", "ї": "и", "ґ": "г"})


def targets_of(texts: list[str], vocab: dict[str, int], bar: int) -> tuple[list[int], list[int]]:
    """Буквы всех слов через разделитель слов и номер слова у каждой буквы."""
    targets: list[int] = []
    owner: list[int] = []
    for k, text in enumerate(texts):
        chars = [vocab[c] for c in text.lower().translate(KIN) if c in vocab and vocab[c] != bar]
        if not chars:
            continue
        if targets:
            targets.append(bar)
            owner.append(-1)
        targets += chars
        owner += [k] * len(chars)
    return targets, owner


def main(wav: str, words_path: str, out_path: str, model_name: str, threads: int = 4) -> None:
    import torch
    import torchaudio
    from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor

    torch.set_num_threads(threads)
    texts = json.load(open(words_path, encoding="utf-8"))
    audio = read_wav(wav)
    tokenizer = Wav2Vec2Processor.from_pretrained(model_name).tokenizer
    model = Wav2Vec2ForCTC.from_pretrained(model_name).eval()
    # Квантование линейных слоёв в int8 не берём: на сервере 08.12.2026 оно не
    # ускорило расчёт (101 с против 103 с на ролике 77 с) и заняло на 1.3 ГБ больше.
    vocab = tokenizer.get_vocab()
    blank, bar = tokenizer.pad_token_id, vocab["|"]

    emissions = []
    size = int(16000 * WINDOW)
    with torch.inference_mode():
        for i in range(0, len(audio), size):
            x = torch.from_numpy(audio[i : i + size].copy())
            if len(x) < 400:  # хвост короче окна свёртки
                continue
            x = (x - x.mean()) / (x.std() + 1e-7)
            emissions.append(torch.log_softmax(model(x[None]).logits, -1)[0])
    emission = torch.cat(emissions)
    step = len(audio) / 16000 / emission.shape[0]

    targets, owner = targets_of(texts, vocab, bar)
    result: list = [None] * len(texts)
    if targets and len(targets) < emission.shape[0]:
        aligned, scores = torchaudio.functional.forced_align(
            emission[None], torch.tensor([targets]), blank=blank
        )
        spans = torchaudio.functional.merge_tokens(aligned[0], scores[0].exp(), blank=blank)
        by_word: dict[int, list] = {}
        for span, k in zip(spans, owner):
            if k >= 0:
                by_word.setdefault(k, []).append(span)
        for k, parts in by_word.items():
            score = float(np.mean([p.score for p in parts]))
            result[k] = [round(parts[0].start * step, 3), round(parts[-1].end * step, 3),
                         round(score, 3)]
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4],
         int(sys.argv[5]) if len(sys.argv) > 5 else 4)
