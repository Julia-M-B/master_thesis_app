import heapq
import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union

import numpy as np

CLEAN_REGEX = re.compile(r"[^a-ząćęłńóśźż0-9\s]")
MULTIPLE_WHITESPACE = re.compile(r"[ \t\n]+")


# order=True: automatically create dunder methods that enable comparing two BeamItem objects
@dataclass(order=True)
class BeamItem:
    """Represents a partial word being explored in the beam.

    Attributes:
        neg_log_prob: Negative log probability (for max-heap using min-heap)
        tokens: List of token IDs forming this partial word
        text: Human-readable text of the partial word
    """

    # ln([0, 1]) = [-inf (token with 0 probability), 0 (token with probability = 1)]
    # since heapq is implemented as min-heap (smallest numbers are at the beginning
    # there is the need to revert the order set by ln(x), which can be achieved
    # by multiplying the value by -1: after multiplying by -1
    # tokens with the lowest probability will have the highest values
    neg_log_prob_normalised: float  # only this will be compared
    neg_log_prob: float = field(compare=False)
    tokens: List[int] = field(compare=False)
    text: str = field(compare=False)


@dataclass(order=True)
class CompletedWord:
    """Represents a completed word with its probability.

    Attributes:
        neg_log_prob: Negative log probability
        tokens: List of token IDs forming the complete word
        text: Human-readable text of the word
        probability: Actual probability (exp of negative neg_log_prob)
    """

    neg_log_prob_normalised: float
    tokens: List[int] = field(compare=False)
    text: str = field(compare=False)
    probability: float = field(compare=False)


class WordPredictionBeamSearch:
    """
    Beam search algorithm for finding top-k most probable next words.
    """

    def __init__(
        self,
        model,
        tokenizer,
        beam_width: int = 50,
        max_word_length: int = 15,
        alpha: float = 0.2,
    ):
        """
        Args:
            model: LSTM model with predict() method that returns token probabilities
            tokenizer: Tokenizer with decode() and check if token starts word
            beam_width: Maximum number of partial words to keep in beam
            max_word_length: Maximum number of tokens per word (prunes longer words)
        """
        self.model = model
        self.tokenizer = tokenizer
        self.beam_width = beam_width
        self.max_word_length = max_word_length
        self.inference_count = 0
        self.start_new_word_char: str = (
            "▁"  # native SentencePiece marker of new word's start
        )
        self.alpha = alpha

        vocab_size = tokenizer.get_piece_size()
        self._id_to_piece: List[str] = [
            tokenizer.id_to_piece(i) for i in range(vocab_size)
        ]
        self._vocab_size = vocab_size
        self._id_to_text: List[str] = [tokenizer.decode([i]) for i in range(vocab_size)]
        self._is_word_start = np.array(
            [piece.startswith(self.start_new_word_char) for piece in self._id_to_piece],
            dtype=bool,
        )
        self._is_letters_only = np.array(
            [text.isalpha() for text in self._id_to_text], dtype=bool
        )

        # Tokens that continue the current word (letters, no word-start marker)
        self._is_continuation = self._is_letters_only & ~self._is_word_start

        # Tokens that can start a word
        is_lone_marker = np.array(
            [piece == self.start_new_word_char for piece in self._id_to_piece],
            dtype=bool,
        )
        self._first_token_mask = self._is_word_start & (
            self._is_letters_only | is_lone_marker
        )

    def starts_new_word(self, token_id: int) -> bool:
        """
        Check if a token starts a new word (piece starts with '▁' marker).
        """
        token_piece = self.tokenizer.id_to_piece(token_id)
        return token_piece.startswith(self.start_new_word_char)

    def contains_letters_only(self, token_id: int) -> bool:
        token_text = self.tokenizer.decode([token_id])
        return token_text.isalpha()

    def get_top_k_words(
        self, context_text: str, k: int = 5
    ) -> List[Tuple[str, float, int]]:
        """
        Find top-k most probable next complete words.

        Args:
            context_text: Input text to predict next word from
            k: Number of top words to return

        Returns:
            List of (word_text, probability, num_tokens) tuples
        """
        # Reset inference counter
        self.inference_count = 0

        # Encode context
        context_text = self._clean_context_text(context_text)
        context_text, unfinished_word = self._extract_unfinished_word(context_text)
        context_tokens = self.tokenizer.encode(context_text)

        # The LSTM state is cached, so the context window is fixed for the whole search
        model_seq_len = getattr(self.model, "seq_len", None)
        if model_seq_len:
            context_tokens = context_tokens[
                -max(1, model_seq_len - self.max_word_length) :
            ]

        if context_tokens:
            probs, hidden = self.model.forward_batch([context_tokens])
        else:
            probs = np.full((1, self._vocab_size), 1.0 / self._vocab_size)
            hidden = None
        self.inference_count += 1

        beam = [
            BeamItem(neg_log_prob_normalised=0.0, neg_log_prob=0.0, tokens=[], text="")
        ]
        # word text -> best-scoring hypothesis that produced it
        completed_words: Dict[str, CompletedWord] = {}
        matching_masks: Dict[Tuple[str, bool], Union[np.ndarray, None]] = {}

        for step in range(self.max_word_length + 1):
            if not beam:
                break

            # new hypothesis, index of its parent in the current beam
            candidates: List[Tuple[BeamItem, int]] = []

            for i, current in enumerate(beam):
                token_probs = probs[i]

                if step == 0:
                    # the first token has to start a new word, otherwise the
                    # model tends to continue the last word of the context
                    allowed = self._first_token_mask
                else:
                    # The word may end here: its probability is the probability of its
                    # tokens times the probability that the next token does NOT
                    # continue it (a word-start token, punctuation, digits, ...).
                    if current.text and (
                        not unfinished_word or current.text.startswith(unfinished_word)
                    ):
                        p_end = 1.0 - float(token_probs[self._is_continuation].sum())
                        self._add_completed_word(
                            completed_words, current, max(p_end, 1e-12)
                        )
                    allowed = self._is_continuation

                if step == self.max_word_length:
                    continue  # words cannot be longer than max_word_length tokens

                # Only tokens consistent with the unfinished word (if any)
                if unfinished_word:
                    matching = self._matching_mask(
                        current.text, unfinished_word, step == 0, matching_masks
                    )
                    if matching is not None:
                        allowed = allowed & matching

                for token_id in self._top_k_indices(
                    token_probs, self.beam_width, allowed
                ):
                    candidates.append(
                        (
                            self._create_new_beam_prefix(
                                current, int(token_id), float(token_probs[token_id])
                            ),
                            i,
                        )
                    )

            # Prune: keep only the beam_width best extensions of this step
            candidates = heapq.nsmallest(
                self.beam_width, candidates, key=lambda c: c[0]
            )

            if len(completed_words) >= k:
                kth_score = heapq.nsmallest(k, completed_words.values())[
                    -1
                ].neg_log_prob_normalised
                bound_divisor = self.max_word_length**self.alpha
                candidates = [
                    c
                    for c in candidates
                    if c[0].neg_log_prob / bound_divisor < kth_score
                ]
            beam = [item for item, _ in candidates]

            # Advance the LSTM by one token for every surviving hypothesis (one batched call)
            if beam and step < self.max_word_length:
                parents = [parent for _, parent in candidates]
                probs, hidden = self.model.forward_batch(
                    [[item.tokens[-1]] for item in beam],
                    self.model.select_hidden(hidden, parents),
                )
                self.inference_count += 1

        # Return top k completed words
        top_words = heapq.nsmallest(k, completed_words.values())

        results = [
            (word.text, word.probability, len(word.tokens)) for word in top_words
        ]

        return results

    @staticmethod
    def _top_k_indices(
        probs: np.ndarray, k: int, mask: Union[np.ndarray, None] = None
    ) -> np.ndarray:
        """
        Token ids of the k most probable tokens (optionally only where mask is True),
        sorted by probability descending; ties keep the lower token id first.
        """
        ids = np.flatnonzero(mask) if mask is not None else None
        p = probs[ids] if ids is not None else probs
        if len(p) > k:
            kth_value = np.partition(p, len(p) - k)[len(p) - k]
            selected = np.flatnonzero(
                p >= kth_value
            )  # includes every tie of the k-th value
        else:
            selected = np.arange(len(p))
        top = selected[np.argsort(-p[selected], kind="stable")][:k]
        return ids[top] if ids is not None else top

    def _matching_mask(
        self,
        current_prefix: str,
        unfinished_word: str,
        beam_init: bool,
        cache: Dict[Tuple[str, bool], Union[np.ndarray, None]],
    ) -> Union[np.ndarray, None]:
        """
        Boolean mask of tokens v such that current_prefix + piece(v) and the
        unfinished word are prefix-compatible (same rule as _get_top_matching_tokens).
        None means that every token is allowed.
        """
        key = (current_prefix, beam_init)
        if key in cache:
            return cache[key]

        unfinished_word = unfinished_word.strip()
        if beam_init and not unfinished_word.startswith(self.start_new_word_char):
            unfinished_word = self.start_new_word_char + unfinished_word

        if current_prefix.startswith(unfinished_word):
            mask = (
                None  # the unfinished word is already covered: any token is consistent
            )
        elif not unfinished_word.startswith(current_prefix):
            mask = np.zeros(self._vocab_size, dtype=bool)  # prefix already diverged
        else:
            rest = unfinished_word[len(current_prefix) :]
            mask = np.fromiter(
                (
                    piece.startswith(rest) or rest.startswith(piece)
                    for piece in self._id_to_piece
                ),
                dtype=bool,
                count=self._vocab_size,
            )
        cache[key] = mask
        return mask

    def _get_top_matching_tokens(
        self,
        token_probs: List[float],
        k: int,
        current_prefix: str,
        unfinished_word: str,
        beam_init: bool = False,
    ) -> List[Tuple[int, float]]:
        unfinished_word = unfinished_word.strip()

        if beam_init and not unfinished_word.startswith(self.start_new_word_char):
            unfinished_word = self.start_new_word_char + unfinished_word

        candidates = []

        for token_id, prob in enumerate(token_probs):
            piece = self._id_to_piece[token_id]

            new_prefix = current_prefix + piece
            if new_prefix.startswith(unfinished_word) or unfinished_word.startswith(
                new_prefix
            ):
                candidates.append((token_id, prob))

        top_k = sorted(candidates, key=lambda x: x[1], reverse=True)[:k]
        return top_k

    @staticmethod
    def _get_top_tokens(token_probs: List[float], k: int) -> List[Tuple[int, float]]:
        """Get top-k tokens by probability."""
        # Create list of (token_id, probability)
        token_prob_pairs = [(i, prob) for i, prob in enumerate(token_probs)]
        # Sort by probability (descending) and take top k
        top_k = sorted(token_prob_pairs, key=lambda x: x[1], reverse=True)[:k]
        return top_k

    def get_word_probability(self, context_text: str, next_word: str):
        context_text = context_text.strip()
        next_word = " " + next_word.strip()
        context_tokens = self.tokenizer.encode(context_text)
        word_tokens = self.tokenizer.encode(next_word)
        log_prob = 0
        for i in range(len(word_tokens)):
            tokens_probs = self.model.predict(context_tokens + word_tokens[:i])
            prob = tokens_probs[word_tokens[i]]
            log_prob += np.log(prob)
        return math.exp(log_prob / (len(word_tokens) ** self.alpha))

    @staticmethod
    def _clean_context_text(context_text: str) -> str:
        context_text = context_text.lower()
        context_text = unicodedata.normalize("NFC", context_text)
        context_text = CLEAN_REGEX.sub("", context_text)
        context_text = MULTIPLE_WHITESPACE.sub(" ", context_text)
        return context_text

    @staticmethod
    def _extract_unfinished_word(context_text: str) -> [str, str]:
        # if context text is empty or ends with a space, all words are finished
        if not context_text or context_text[-1] == " ":
            return context_text, ""
        words = context_text.split()
        return " ".join(words[:-1]), words[-1]

    def _add_completed_word(
        self,
        completed_words: Dict[str, "CompletedWord"],
        current: BeamItem,
        p_end: float,
    ) -> None:
        """Store the word formed by `current` if it beats the same word found via other tokens."""
        score = (current.neg_log_prob - math.log(p_end)) / (
            len(current.tokens) ** self.alpha
        )
        word = CompletedWord(
            neg_log_prob_normalised=score,
            tokens=current.tokens,
            text=current.text,
            probability=math.exp(-score),
        )
        best = completed_words.get(word.text)
        if best is None or word < best:
            completed_words[word.text] = word

    def _create_new_beam_prefix(
        self, current_prefix: BeamItem, token_id: int, token_prob: float
    ) -> BeamItem | None:
        new_tokens = current_prefix.tokens + [token_id]
        new_text = current_prefix.text + self._id_to_text[token_id]
        new_log_prob = current_prefix.neg_log_prob - math.log(token_prob)
        new_log_prob_normalised = new_log_prob / (len(new_tokens) ** self.alpha)
        return BeamItem(
            neg_log_prob_normalised=new_log_prob_normalised,
            neg_log_prob=new_log_prob,
            tokens=new_tokens,
            text=new_text,
        )


def create_beam_searcher(
    model_dir: str = None,
    beam_width: int = 30,
    max_word_length: int = 5,
    device: str = None,
    alpha: float = 0.0,
    seq_len: int = 128,
    model_name: Optional[str] = None,
):
    """
    Create a beam searcher with real model and tokenizer.

    Args:
        model_dir: Directory containing model.pt and spm_pl.model. If None, files are
                   resolved (and downloaded if needed) via the model store.
        beam_width: Maximum number of partial words to keep in beam
        max_word_length: Maximum number of tokens per word
        device: Device to run model on ('cpu' or 'cuda'). If None, defaults to CPU.
        model_name: Model filename. If None, uses the APP_MODEL_NAME env var.

    Returns:
        WordPredictionBeamSearch instance
    """
    from aac_app.predictions.model_loader import load_model_and_tokenizer

    model, tokenizer = load_model_and_tokenizer(
        model_dir=model_dir, device=device, seq_len=seq_len, model_name=model_name
    )

    return WordPredictionBeamSearch(
        model=model,
        tokenizer=tokenizer,
        beam_width=beam_width,
        max_word_length=max_word_length,
        alpha=alpha,
    )
