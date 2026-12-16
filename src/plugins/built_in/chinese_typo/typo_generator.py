"""
错别字生成器 - 基于拼音和字频的中文错别字生成工具
"""

from collections import defaultdict
from threading import Lock
from typing import Dict, List, Optional, Tuple

from pypinyin import Style, pinyin

import jieba
import logging
import math
import os
import random

logger = logging.getLogger("typo_gen")
_data_lock = Lock()
_cache_state_lock = Lock()

_pinyin_dict_cache: Optional[Dict[str, List[str]]] = None
_char_frequency_cache: Optional[Dict[str, float]] = None
_homophone_index_cache: Optional[Dict[Tuple[str, ...], List[Tuple[str, int]]]] = None
_cache_generation = 0


class ChineseTypoGenerator:
    def __init__(self, error_rate=0.3, min_freq=5, tone_error_rate=0.2, word_replace_rate=0.3, max_freq_diff=200):
        """
        初始化错别字生成器

        参数:
            error_rate: 单字替换概率
            min_freq: 最小字频阈值
            tone_error_rate: 声调错误概率
            word_replace_rate: 整词替换概率
            max_freq_diff: 最大允许的频率差异
        """
        self.error_rate = error_rate
        self.min_freq = min_freq
        self.tone_error_rate = tone_error_rate
        self.word_replace_rate = word_replace_rate
        self.max_freq_diff = max_freq_diff

        self.pinyin_dict, self.char_frequency, self._word_homophone_index = self._ensure_loaded(
            build_homophones=word_replace_rate > 0
        )

    @staticmethod
    def _is_cache_stale(generation: int) -> bool:
        with _cache_state_lock:
            return generation != _cache_generation

    @classmethod
    def clear_caches(cls, *, homophone_only: bool = False) -> None:
        """释放进程内共享字典与拼音索引缓存。"""
        global _cache_generation, _char_frequency_cache, _homophone_index_cache, _pinyin_dict_cache
        with _cache_state_lock:
            _cache_generation += 1
            _homophone_index_cache = None
            if not homophone_only:
                _pinyin_dict_cache = None
                _char_frequency_cache = None

    @classmethod
    def warm_up(cls, *, build_homophones: bool = True) -> None:
        """单趟加载共享字频、拼音映射及按需构建的整词同音索引。"""
        global _char_frequency_cache, _homophone_index_cache, _pinyin_dict_cache
        with _cache_state_lock:
            if (
                _pinyin_dict_cache is not None
                and _char_frequency_cache is not None
                and (not build_homophones or _homophone_index_cache is not None)
            ):
                return

        with _data_lock:
            with _cache_state_lock:
                generation = _cache_generation
                need_pinyin = _pinyin_dict_cache is None
                need_char_freq = _char_frequency_cache is None
                need_homophones = build_homophones and _homophone_index_cache is None

            if not (need_pinyin or need_char_freq or need_homophones):
                return

            if need_pinyin:
                pinyin_dict = cls._create_pinyin_dict()
                with _cache_state_lock:
                    if generation != _cache_generation:
                        return
                    _pinyin_dict_cache = pinyin_dict

            if need_char_freq or need_homophones:
                dict_path = os.path.join(os.path.dirname(jieba.__file__), "dict.txt")
                char_freq: Dict[str, int] = defaultdict(int)
                word_freqs: Dict[str, int] = {}
                with open(dict_path, "r", encoding="utf-8") as f:
                    for line_no, line in enumerate(f):
                        if line_no & 4095 == 0 and cls._is_cache_stale(generation):
                            return
                        parts = line.strip().split()
                        if len(parts) < 2:
                            continue
                        word, freq = parts[0], int(parts[1])
                        if need_char_freq:
                            for char in word:
                                if "\u4e00" <= char <= "\u9fff":
                                    char_freq[char] += freq
                        if (
                            need_homophones
                            and freq > 0
                            and len(word) > 1
                            and all("\u4e00" <= char <= "\u9fff" for char in word)
                        ):
                            word_freqs[word] = freq

                if need_char_freq:
                    max_freq = max(char_freq.values())
                    normalized_freq = {char: freq / max_freq * 1000 for char, freq in char_freq.items()}
                    with _cache_state_lock:
                        if generation != _cache_generation:
                            return
                        _char_frequency_cache = normalized_freq

                if need_homophones:
                    grouped: Dict[Tuple[str, ...], List[Tuple[str, int]]] = defaultdict(list)
                    for idx, (word, freq) in enumerate(word_freqs.items()):
                        if idx & 2047 == 0 and cls._is_cache_stale(generation):
                            return
                        syllables = tuple(cls._get_word_pinyin(word))
                        if len(syllables) != len(word) or any(not syllable for syllable in syllables):
                            continue
                        grouped[syllables].append((word, freq))
                    index = {
                        syllables: sorted(items, key=lambda item: item[1], reverse=True)
                        for syllables, items in grouped.items()
                    }
                    with _cache_state_lock:
                        if generation != _cache_generation:
                            return
                        _homophone_index_cache = index

    @classmethod
    def _ensure_loaded(
        cls, *, build_homophones: bool
    ) -> Tuple[
        Dict[str, List[str]],
        Dict[str, float],
        Optional[Dict[Tuple[str, ...], List[Tuple[str, int]]]],
    ]:
        while True:
            cls.warm_up(build_homophones=build_homophones)
            with _cache_state_lock:
                pinyin_dict = _pinyin_dict_cache
                char_frequency = _char_frequency_cache
                homophone_index = _homophone_index_cache if build_homophones else None
            if pinyin_dict is not None and char_frequency is not None and (not build_homophones or homophone_index is not None):
                return pinyin_dict, char_frequency, homophone_index

    @staticmethod
    def _create_pinyin_dict() -> Dict[str, List[str]]:
        """
        创建拼音到汉字的映射字典
        """
        pinyin_dict: Dict[str, List[str]] = defaultdict(list)
        for codepoint in range(0x4E00, 0x9FFF):
            char = chr(codepoint)
            py = pinyin(char, style=Style.TONE3)[0][0]
            pinyin_dict[py].append(char)
        return dict(pinyin_dict)

    @staticmethod
    def _is_chinese_char(char: str) -> bool:
        """
        判断是否为汉字
        """
        return len(char) == 1 and "\u4e00" <= char <= "\u9fff"

    @staticmethod
    def _get_similar_tone_pinyin(py):
        """
        获取相似声调的拼音
        """
        # 检查拼音是否为空或无效
        if not py or len(py) < 1:
            return py

        # 如果最后一个字符不是数字，说明可能是轻声或其他特殊情况
        if not py[-1].isdigit():
            # 为非数字结尾的拼音添加数字声调1
            return f"{py}1"

        base = py[:-1]  # 去掉声调
        tone = int(py[-1])  # 获取声调

        # 处理轻声（通常用5表示）或无效声调
        if tone not in [1, 2, 3, 4]:
            return base + str(random.choice([1, 2, 3, 4]))

        # 正常处理声调
        possible_tones = [1, 2, 3, 4]
        possible_tones.remove(tone)  # 移除原声调
        new_tone = random.choice(possible_tones)  # 随机选择一个新声调
        return base + str(new_tone)

    def _calculate_replacement_probability(self, orig_freq, target_freq):
        """
        根据频率差计算替换概率
        """
        if target_freq > orig_freq:
            return 1.0  # 如果替换字频率更高，保持原有概率

        freq_diff = orig_freq - target_freq
        if freq_diff > self.max_freq_diff:
            return 0.0  # 频率差太大，不替换

        # 使用指数衰减函数计算概率
        # 频率差为0时概率为1，频率差为max_freq_diff时概率接近0
        return math.exp(-3 * freq_diff / self.max_freq_diff)

    def _get_similar_frequency_chars(self, char, py, num_candidates=5):
        """
        获取与给定字频率相近的同音字，可能包含声调错误
        """
        homophones = []

        # 有一定概率使用错误声调
        if random.random() < self.tone_error_rate:
            wrong_tone_py = self._get_similar_tone_pinyin(py)
            homophones.extend(self.pinyin_dict.get(wrong_tone_py, []))

        # 添加正确声调的同音字
        homophones.extend(self.pinyin_dict.get(py, []))

        if not homophones:
            return None

        # 获取原字的频率
        orig_freq = self.char_frequency.get(char, 0)

        # 计算所有同音字与原字的频率差，并过滤掉低频字
        freq_diff = [
            (h, self.char_frequency.get(h, 0))
            for h in homophones
            if h != char and self.char_frequency.get(h, 0) >= self.min_freq
        ]

        if not freq_diff:
            return None

        # 计算每个候选字的替换概率
        candidates_with_prob = []
        for h, freq in freq_diff:
            prob = self._calculate_replacement_probability(orig_freq, freq)
            if prob > 0:  # 只保留有效概率的候选字
                candidates_with_prob.append((h, prob))

        if not candidates_with_prob:
            return None

        # 根据概率排序
        candidates_with_prob.sort(key=lambda x: x[1], reverse=True)

        # 返回概率最高的几个字
        return [char for char, _ in candidates_with_prob[:num_candidates]]

    @staticmethod
    def _get_word_pinyin(word):
        """
        获取词语的拼音列表
        """
        return [py[0] for py in pinyin(word, style=Style.TONE3)]

    @staticmethod
    def _segment_sentence(sentence):
        """
        使用jieba分词，返回词语列表
        """
        return list(jieba.cut(sentence))

    def _get_word_homophones(
        self, word: str, *, syllables: Optional[Tuple[str, ...]] = None
    ) -> List[str]:
        """
        获取整个词的同音词，只返回高频的有意义词语
        """
        if len(word) <= 1 or self.word_replace_rate <= 0 or self._word_homophone_index is None:
            return []
        if any(not self._is_chinese_char(char) for char in word):
            return []

        if syllables is None:
            syllables = tuple(self._get_word_pinyin(word))
        if len(syllables) != len(word):
            return []
        candidates = self._word_homophone_index.get(syllables, [])
        if not candidates:
            return []
        # 原始词频直接来自同一整词索引，不再常驻第二份全量词典。
        original_word_freq = next((freq for candidate_word, freq in candidates if candidate_word == word), 0)
        min_word_freq = original_word_freq * 0.1  # 设置最小词频为原词频的10%

        homophones = []
        for new_word, new_word_freq in candidates:
            if new_word == word or new_word_freq <= 0 or new_word_freq < min_word_freq:
                continue
            # 计算词的平均字频（考虑字频和词频）
            char_avg_freq = sum(self.char_frequency.get(char, 0) for char in new_word) / len(new_word)
            # 综合评分：结合词频和字频
            combined_score = new_word_freq * 0.7 + char_avg_freq * 0.3
            if combined_score >= self.min_freq:
                homophones.append((new_word, combined_score))

        # 按综合分数排序并限制返回数量
        sorted_homophones = sorted(homophones, key=lambda item: item[1], reverse=True)
        return [item for item, _score in sorted_homophones[:5]]  # 限制返回前5个结果

    def create_typo_sentence(self, sentence):
        """
        创建包含同音字错误的句子，支持词语级别和字级别的替换

        参数:
            sentence: 输入的中文句子

        返回:
            typo_sentence: 包含错别字的句子
            correction_suggestion: 随机选择的一个纠正建议，返回正确的字/词
        """
        result = []
        word_typos = []  # 记录词语错误对(错词,正确词)
        char_typos = []  # 记录单字错误对(错字,正确字)

        # 分词
        words = self._segment_sentence(sentence)

        for word in words:
            # 含非汉字的词（标点、空格、中英/数字混合词如 "QQ号"）直接原样保留，避免 pypinyin 长度不齐导致截断。
            if not word or any(not self._is_chinese_char(c) for c in word):
                result.append(word)
                continue

            word_pinyin: Optional[List[str]] = None

            # 尝试整词替换；仅在抽签命中后计算一次拼音并复用。
            if self.word_replace_rate > 0 and len(word) > 1 and random.random() < self.word_replace_rate:
                word_pinyin = self._get_word_pinyin(word)
                word_homophones = self._get_word_homophones(word, syllables=tuple(word_pinyin))
                if word_homophones:
                    typo_word = random.choice(word_homophones)
                    result.append(typo_word)
                    word_typos.append((typo_word, word))  # 记录(错词,正确词)对
                    continue

            # 如果不进行整词替换，则进行单字替换
            if len(word) == 1:
                char = word
                if random.random() < self.error_rate:
                    py = word_pinyin[0] if word_pinyin is not None else self._get_word_pinyin(char)[0]
                    similar_chars = self._get_similar_frequency_chars(char, py)
                    if similar_chars:
                        typo_char = random.choice(similar_chars)
                        typo_freq = self.char_frequency.get(typo_char, 0)
                        orig_freq = self.char_frequency.get(char, 0)
                        replace_prob = self._calculate_replacement_probability(orig_freq, typo_freq)
                        if random.random() < replace_prob:
                            result.append(typo_char)
                            char_typos.append((typo_char, char))  # 记录(错字,正确字)对
                            continue
                result.append(char)
            else:
                # 处理多字词的单字替换；先抽签，命中后再按需计算拼音。
                word_error_rate = self.error_rate * (0.7 ** (len(word) - 1))
                hit_mask = [random.random() < word_error_rate for _ in word]
                if not any(hit_mask):
                    result.append(word)
                    continue
                if word_pinyin is None:
                    word_pinyin = self._get_word_pinyin(word)
                word_result = []
                for char, py, hit in zip(word, word_pinyin, hit_mask, strict=True):
                    if hit:
                        similar_chars = self._get_similar_frequency_chars(char, py)
                        if similar_chars:
                            typo_char = random.choice(similar_chars)
                            typo_freq = self.char_frequency.get(typo_char, 0)
                            orig_freq = self.char_frequency.get(char, 0)
                            replace_prob = self._calculate_replacement_probability(orig_freq, typo_freq)
                            if random.random() < replace_prob:
                                word_result.append(typo_char)
                                char_typos.append((typo_char, char))  # 记录(错字,正确字)对
                                continue
                    word_result.append(char)
                result.append("".join(word_result))

        # 优先从词语错误中选择，如果没有则从单字错误中选择
        correction_suggestion = None
        # 50%概率返回纠正建议
        if random.random() < 0.5:
            if word_typos:
                _wrong_word, correct_word = random.choice(word_typos)
                correction_suggestion = correct_word
            elif char_typos:
                _wrong_char, correct_char = random.choice(char_typos)
                correction_suggestion = correct_char

        return "".join(result), correction_suggestion
