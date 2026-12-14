import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.preprocessing_service import PreprocessingService
from app.services.tfidf_service import TfidfService


EXACT_WORD_PATTERN = re.compile(r"[^\W_]+")
MIN_HIGHLIGHT_EDGE_COVERAGE = 0.70


class SimilarityService:
    def __init__(
        self,
        preprocessor: Optional[PreprocessingService] = None,
        tfidf_service: Optional[TfidfService] = None,
    ):
        self.preprocessor = preprocessor or PreprocessingService()
        self.tfidf_service = tfidf_service or TfidfService()

    def clean_text(self, text: str) -> str:
        return self.preprocessor.clean_text(text or "")

    def calculate_text_similarity(self, text_a: str, text_b: str) -> float:
        clean_a = self.clean_text(text_a)
        clean_b = self.clean_text(text_b)
        return self.calculate_clean_text_similarity(clean_a, clean_b)

    def calculate_clean_text_similarity(self, clean_text_a: str, clean_text_b: str) -> float:
        return self.tfidf_service.calculate_pair_similarity(clean_text_a, clean_text_b)

    def repository_scoring_text(self, extracted: Dict[str, Any]) -> str:
        """Keep sentence and page boundaries before cleaning removes punctuation."""
        body = extracted.get("full_text")
        if not body:
            return extracted["cleaned_text"]
        sentences = re.split(r"(?<=[.!?])\s+|\n+", body)
        return "\n".join(self.clean_text(sentence) for sentence in sentences if sentence.strip())

    def _tokenize_with_positions(self, text: str) -> List[Dict[str, Any]]:
        tokens = []
        clean_cache = {}

        for match in re.finditer(r"[A-Za-z]+", text or ""):
            raw_word = match.group(0)
            cache_key = raw_word.lower()
            clean_word = clean_cache.get(cache_key)
            if clean_word is None:
                clean_word = self.clean_text(cache_key)
                clean_cache[cache_key] = clean_word

            for clean_token in clean_word.split():
                if clean_token:
                    tokens.append({
                        "clean": clean_token,
                        "start": match.start(),
                        "end": match.end(),
                    })

        return tokens

    def _normalize_exact_text(self, text: str) -> str:
        """Normalisasi ringan untuk memverifikasi teks yang akan di-highlight.

        TF-IDF dan preprocessing sengaja menghapus stopword agar perhitungan
        similarity lebih stabil. Highlight membutuhkan aturan yang lebih ketat:
        hanya perbedaan kapitalisasi dan tanda baca yang boleh diabaikan.
        """
        return re.sub(r"[\W_]+", " ", text or "", flags=re.UNICODE).strip().lower()

    @staticmethod
    def _extend_matching_edges(
        target: str, reference: str,
        target_range: Tuple[int, int], reference_range: Tuple[int, int],
    ) -> Tuple[Tuple[int, int], Tuple[int, int]]:
        """Include adjacent literal words omitted by the matching tokenizer."""
        target_start, target_end = target_range
        reference_start, reference_end = reference_range
        target_left = list(EXACT_WORD_PATTERN.finditer(target, 0, target_start))
        reference_left = list(EXACT_WORD_PATTERN.finditer(reference, 0, reference_start))
        for target_word, reference_word in zip(reversed(target_left), reversed(reference_left)):
            if target_word.group().lower() != reference_word.group().lower():
                break
            target_start, reference_start = target_word.start(), reference_word.start()

        target_right = EXACT_WORD_PATTERN.finditer(target, target_end)
        reference_right = EXACT_WORD_PATTERN.finditer(reference, reference_end)
        for target_word, reference_word in zip(target_right, reference_right):
            if target_word.group().lower() != reference_word.group().lower():
                break
            target_end, reference_end = target_word.end(), reference_word.end()
        return (target_start, target_end), (reference_start, reference_end)

    def _find_matching_segments(
        self,
        target_sentence: str,
        reference_sentence: str,
        min_segment_tokens: int = 3,
    ) -> List[Dict[str, Any]]:
        target_tokens = self._tokenize_with_positions(target_sentence)
        reference_tokens = self._tokenize_with_positions(reference_sentence)

        if (
            len(target_tokens) < min_segment_tokens
            or len(reference_tokens) < min_segment_tokens
        ):
            return []

        reference_starts: Dict[str, List[int]] = {}
        for index, token in enumerate(reference_tokens):
            reference_starts.setdefault(token["clean"], []).append(index)

        segments = []
        target_index = 0
        while target_index < len(target_tokens):
            best_length = 0
            best_reference_start = None

            for reference_start in reference_starts.get(target_tokens[target_index]["clean"], []):
                length = 0
                while (
                    target_index + length < len(target_tokens)
                    and reference_start + length < len(reference_tokens)
                    and target_tokens[target_index + length]["clean"]
                    == reference_tokens[reference_start + length]["clean"]
                ):
                    length += 1

                if length > best_length:
                    best_length = length
                    best_reference_start = reference_start

            if best_length >= min_segment_tokens and best_reference_start is not None:
                target_start = target_tokens[target_index]["start"]
                target_end = target_tokens[target_index + best_length - 1]["end"]
                reference_start = reference_tokens[best_reference_start]["start"]
                reference_end = reference_tokens[best_reference_start + best_length - 1]["end"]
                original_range = (target_start, target_end)

                if (
                    best_length / len(target_tokens) >= MIN_HIGHLIGHT_EDGE_COVERAGE
                    and self._normalize_exact_text(target_sentence[target_start:target_end])
                    == self._normalize_exact_text(reference_sentence[reference_start:reference_end])
                ):
                    (target_start, target_end), (reference_start, reference_end) = self._extend_matching_edges(
                        target_sentence, reference_sentence, original_range, (reference_start, reference_end),
                    )

                target_text = target_sentence[target_start:target_end].strip()
                reference_text = reference_sentence[reference_start:reference_end].strip()
                if target_text and reference_text:
                    segments.append({
                        "text": target_text,
                        "reference_text": reference_text,
                        "start_position": target_start,
                        "end_position": target_end,
                        "token_count": best_length,
                        "edges_extended": (target_start, target_end) != original_range,
                    })

                target_index += best_length
            else:
                target_index += 1

        return segments

    def _ranges_overlap(self, left: Tuple[int, int], right: Tuple[int, int]) -> bool:
        return left[0] < right[1] and right[0] < left[1]

    @staticmethod
    def _page_positions(item: Dict[str, Any], start: int, end: int) -> Dict[str, int]:
        """Keep sentence-relative offsets and carry the exact page occurrence."""
        page_start = item.get("page_start_position")
        page_end = item.get("page_end_position")
        sentence = item.get("sentence") or ""
        if (
            type(page_start) is int and type(page_end) is int
            and page_start >= 0 and page_end - page_start == len(sentence)
            and 0 <= start < end <= len(sentence)
        ):
            return {
                "page_start_position": page_start + start,
                "page_end_position": page_start + end,
            }
        return {}

    def build_sentence_reference_corpus(
        self,
        sentences: Sequence[Dict[str, Any]],
        matched_source: str,
        source_document_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        reference_corpus = []

        for item in sentences:
            sentence = (item.get("sentence") or "").strip()
            clean_sentence = self.clean_text(sentence)
            if clean_sentence.strip():
                reference_corpus.append({
                    "clean": clean_sentence,
                    "sentence": sentence,
                    "matched_source": matched_source,
                    "source_document_id": source_document_id,
                    "source_chunk_index": item.get("chunk_index"),
                    "source_page": item.get("page"),
                    "chapter": item.get("chapter"),
                })

        return reference_corpus

    def find_sentence_matches(
        self,
        target_sentences: Sequence[Dict[str, Any]],
        reference_sentences: Sequence[Dict[str, Any]],
        matched_source: str,
        source_document_id: Optional[int] = None,
        threshold: float = 0.70,
    ) -> List[Dict[str, Any]]:
        reference_corpus = self.build_sentence_reference_corpus(
            reference_sentences,
            matched_source,
            source_document_id=source_document_id,
        )
        return self.find_sentence_matches_against_references(
            target_sentences=target_sentences,
            reference_corpus=reference_corpus,
            threshold=threshold,
        )

    def find_sentence_matches_per_source(
        self,
        target_sentences: Sequence[Dict[str, Any]],
        reference_corpus: Sequence[Dict[str, Any]],
        threshold: float = 0.70,
    ) -> List[Dict[str, Any]]:
        """Match each repository document independently.

        A repository check can contain duplicate documents.  Running one
        matcher against their combined corpus assigns tied sentences to just
        one source based on corpus order.  Grouping the corpus first makes the
        persisted match count and page list describe each source document.
        """
        references_by_source: Dict[Tuple[Optional[int], str], List[Dict[str, Any]]] = {}
        for reference in reference_corpus:
            source_key = (
                reference.get("source_document_id"),
                str(reference.get("matched_source") or ""),
            )
            references_by_source.setdefault(source_key, []).append(reference)

        matches = []
        for source_references in references_by_source.values():
            matches.extend(
                self.find_sentence_matches_against_references(
                    target_sentences=target_sentences,
                    reference_corpus=source_references,
                    threshold=threshold,
                )
            )
        return matches

    def find_sentence_matches_against_references(
        self,
        target_sentences: Sequence[Dict[str, Any]],
        reference_corpus: Sequence[Dict[str, Any]],
        threshold: float = 0.70,
        min_segment_tokens: int = 3,
        max_reference_matches: int = 3,
    ) -> List[Dict[str, Any]]:
        valid_references = [
            item for item in reference_corpus
            if (item.get("clean") or "").strip()
        ]

        valid_targets = []
        for item in target_sentences:
            sentence = (item.get("sentence") or "").strip()
            clean_sentence = self.clean_text(sentence)
            if clean_sentence.strip():
                valid_targets.append((item, clean_sentence))

        if not valid_references or not valid_targets:
            return []

        exact_references = {}
        for index, reference in enumerate(valid_references):
            key = (self._normalize_exact_text(reference.get("sentence", "")), reference["clean"].strip())
            exact_references.setdefault(key, index)

        top_matches_by_target = self.tfidf_service.find_top_matches(
            query_texts=[clean for _, clean in valid_targets],
            corpus_texts=[item["clean"] for item in valid_references],
            top_n=max_reference_matches,
        )

        matches = []
        for (target_item, clean), top_matches in zip(valid_targets, top_matches_by_target):
            target_sentence = (target_item.get("sentence") or "").strip()
            target_token_count = len(self._tokenize_with_positions(target_sentence))
            # The minimum also applies to the exact-sentence fallback below.
            # Otherwise one/two-word fragments can bypass the segment minimum.
            if target_token_count < min_segment_tokens:
                continue

            # Several references can have the same cleaned words despite
            # different raw wording. Check the literal match even if those ties
            # push it out of the cosine shortlist.
            normalized = self._normalize_exact_text(target_sentence)
            exact_index = exact_references.get((normalized, clean.strip()))
            if exact_index is not None and any(len(token) > 1 for token in clean.split()):
                top_matches = [{"index": exact_index, "score": 1.0}, *top_matches]

            emitted_segments = []
            emitted_sentence_match = False
            best_sentence_match = None

            for best_match in top_matches:
                score = best_match["score"]
                reference_index = int(best_match["index"])

                if reference_index < 0:
                    continue

                reference = valid_references[reference_index]
                reference_sentence = reference.get("sentence", "")
                if best_sentence_match is None or score > best_sentence_match["score"]:
                    best_sentence_match = {
                        "score": score,
                        "reference": reference,
                    }

                segments = self._find_matching_segments(
                    target_sentence=target_sentence,
                    reference_sentence=reference_sentence,
                    min_segment_tokens=min_segment_tokens,
                )

                if (
                    segments
                    and score >= threshold
                    and normalized == self._normalize_exact_text(reference_sentence)
                ):
                    emitted_segments = []
                    matches.append({
                        "page": target_item.get("page"),
                        "chapter": target_item.get("chapter"),
                        "sentence": target_sentence,
                        "submitted_sentence": target_sentence,
                        "similarity": round(score * 100, 2),
                        "matched_source": reference.get("matched_source", ""),
                        "source_document_id": reference.get("source_document_id"),
                        "source_chunk_index": reference.get("source_chunk_index"),
                        "source_page": reference.get("source_page"),
                        "source_chapter": reference.get("chapter"),
                        "reference_sentence": reference_sentence,
                        "reference_full_sentence": reference_sentence,
                        "match_type": "sentence",
                        "start_position": 0,
                        "end_position": len(target_sentence),
                        **self._page_positions(target_item, 0, len(target_sentence)),
                    })
                    emitted_sentence_match = True
                    break

                for segment in segments:
                    if (
                        self._normalize_exact_text(segment["text"])
                        != self._normalize_exact_text(segment["reference_text"])
                    ):
                        continue

                    start, end = segment["start_position"], segment["end_position"]
                    overlapping = [
                        match for match in emitted_segments
                        if self._ranges_overlap((start, end), (match["start_position"], match["end_position"]))
                    ]
                    if overlapping:
                        # A later chunk can supply an edge omitted by an earlier
                        # chunk from the same source. Keep the more complete span.
                        if not segment["edges_extended"] or not all(
                            match["source_document_id"] == reference.get("source_document_id")
                            and match["matched_source"] == reference.get("matched_source", "")
                            and start <= match["start_position"] < match["end_position"] <= end
                            and (start, end) != (match["start_position"], match["end_position"])
                            for match in overlapping
                        ):
                            continue
                        emitted_segments = [match for match in emitted_segments if match not in overlapping]

                    coverage_score = (
                        segment["token_count"] / target_token_count
                        if target_token_count else 0.0
                    )
                    emitted_segments.append({
                        "page": target_item.get("page"),
                        "chapter": target_item.get("chapter"),
                        "sentence": segment["text"],
                        "submitted_sentence": target_sentence,
                        "similarity": round(max(score, coverage_score) * 100, 2),
                        "matched_source": reference.get("matched_source", ""),
                        "source_document_id": reference.get("source_document_id"),
                        "source_chunk_index": reference.get("source_chunk_index"),
                        "source_page": reference.get("source_page"),
                        "source_chapter": reference.get("chapter"),
                        "reference_sentence": segment["reference_text"],
                        "reference_full_sentence": reference_sentence,
                        "match_type": "segment",
                        "start_position": segment["start_position"],
                        "end_position": segment["end_position"],
                        **self._page_positions(
                            target_item, segment["start_position"], segment["end_position"]
                        ),
                    })

            if emitted_sentence_match:
                continue

            if emitted_segments:
                matches.extend(emitted_segments)
                continue

            if not best_sentence_match or best_sentence_match["score"] < threshold:
                continue

            reference = best_sentence_match["reference"]
            reference_sentence = reference.get("sentence", "")
            if (
                normalized != self._normalize_exact_text(reference_sentence)
            ):
                continue

            matches.append({
                "page": target_item.get("page"),
                "chapter": target_item.get("chapter"),
                "sentence": target_sentence,
                "submitted_sentence": target_sentence,
                "similarity": round(best_sentence_match["score"] * 100, 2),
                "matched_source": reference.get("matched_source", ""),
                "source_document_id": reference.get("source_document_id"),
                "source_chunk_index": reference.get("source_chunk_index"),
                "source_page": reference.get("source_page"),
                "source_chapter": reference.get("chapter"),
                "reference_sentence": reference_sentence,
                "reference_full_sentence": reference_sentence,
                "match_type": "sentence",
                "start_position": 0,
                "end_position": len(target_sentence),
                **self._page_positions(target_item, 0, len(target_sentence)),
            })

        return matches
