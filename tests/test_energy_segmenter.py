"""Regression tests for EnergySegmenter.

The live inbound path bypasses webrtcvad and used blind 2-second time chunks, so
utterances reached STT cut mid-word (measured ~2.5x the WER of whole utterances).
These tests pin the shapes that matter: a complete utterance is emitted once, on
trailing silence; a continuous talker is capped rather than buffered forever; and
barge-in is signalled early and only once per run of speech.
"""
import math
import struct
import sys

sys.path.insert(0, "/opt/agent-voice/src")

from agent_voice.pipeline import IN_RATE, EnergySegmenter  # noqa: E402

FRAME_MS = 20
FRAME_SAMPLES = IN_RATE * FRAME_MS // 1000


def pcm(seconds, amplitude):
    """16 kHz s16 mono: a tone at `amplitude` (0 = silence)."""
    samples = int(IN_RATE * seconds)
    if amplitude == 0:
        return b"\x00\x00" * samples
    return b"".join(
        struct.pack("<h", int(amplitude * math.sin(2 * math.pi * 220 * i / IN_RATE)))
        for i in range(samples)
    )


def frames(pcm_bytes):
    step = FRAME_SAMPLES * 2
    return [pcm_bytes[i:i + step] for i in range(0, len(pcm_bytes), step)]


SPEECH = 3000   # rms ~2120, well over the 300 gate
QUIET = 40      # rms ~28, under the gate


def run(seg, pcm_bytes):
    utts, barbs = [], 0
    for f in frames(pcm_bytes):
        got, barge = seg.feed(f)
        utts += got
        barbs += 1 if barge else 0
    return utts, barbs


def test_silence_alone_emits_nothing():
    utts, barbs = run(EnergySegmenter(), pcm(3.0, 0))
    assert utts == [], f"silence produced {len(utts)} utterances"
    assert barbs == 0, "silence must not signal barge-in"


def test_speech_then_silence_emits_one_complete_utterance():
    seg = EnergySegmenter()
    utts, _ = run(seg, pcm(1.2, SPEECH) + pcm(1.0, QUIET))
    assert len(utts) == 1, f"expected 1 utterance, got {len(utts)}"
    # The whole 1.2 s of speech must be inside it; emission happens once 0.6 s of
    # trailing silence has accumulated, so the tail may stop short of the full 1.0 s.
    speech_bytes = IN_RATE * 2 * 1.2
    assert len(utts[0]) >= speech_bytes, "utterance lost speech"
    assert len(utts[0]) <= speech_bytes + IN_RATE * 2 * 0.7, "utterance over-long"


def test_short_blip_below_minimum_is_dropped():
    seg = EnergySegmenter()
    utts, _ = run(seg, pcm(0.2, SPEECH) + pcm(1.0, QUIET))
    assert utts == [], "a 0.2 s blip (under the 0.5 s floor) should not reach STT"


def test_leading_silence_is_trimmed_from_the_utterance():
    """A caller quiet for 3 s before a question must not hand STT 3 s of dead air."""
    seg = EnergySegmenter()
    utts, _ = run(seg, pcm(3.0, QUIET) + pcm(1.2, SPEECH) + pcm(1.0, QUIET))
    assert len(utts) == 1, f"expected 1 utterance, got {len(utts)}"
    secs = len(utts[0]) / 2 / IN_RATE
    assert secs < 2.5, f"leading silence not trimmed ({secs:.1f}s sent to STT)"
    assert secs >= 1.2, "the speech itself was lost"


def test_continuous_talker_is_capped_not_unbounded():
    seg = EnergySegmenter(max_seconds=2.0)
    utts, _ = run(seg, pcm(6.0, SPEECH))
    assert len(utts) >= 2, "a 6 s monologue must be chunked, not buffered forever"
    assert all(len(u) <= IN_RATE * 2 * 2.1 for u in utts), "cap exceeded"


def test_barge_in_signals_early_and_once_per_run():
    seg = EnergySegmenter()
    _, barbs = run(seg, pcm(1.0, SPEECH))
    assert barbs == 1, f"expected exactly 1 barge-in per run of speech, got {barbs}"

    # a fresh run of speech signals again; silence in between re-arms it
    seg2 = EnergySegmenter()
    _, b1 = run(seg2, pcm(0.5, SPEECH))
    run(seg2, pcm(1.0, QUIET))
    _, b2 = run(seg2, pcm(0.5, SPEECH))
    assert b1 == 1 and b2 == 1, "barge-in must re-arm after silence"


def test_barge_in_fires_within_a_fraction_of_a_second():
    """It must not wait for a 2 s chunk boundary — that was the old behaviour."""
    seg = EnergySegmenter(barge_after=0.15)
    barbs_at = None
    t = 0.0
    for f in frames(pcm(1.0, SPEECH)):
        _, barge = seg.feed(f)
        t += FRAME_MS / 1000
        if barge and barbs_at is None:
            barbs_at = t
    assert barbs_at is not None and barbs_at <= 0.3, f"barge-in took {barbs_at}s"


def test_flush_emits_pending_audio_on_call_end():
    seg = EnergySegmenter()
    for f in frames(pcm(0.8, SPEECH)):
        seg.feed(f)
    out = seg.flush()
    assert len(out) == 1, "flush should emit the pending partial utterance"


def test_flush_drops_a_buffer_with_no_real_speech():
    seg = EnergySegmenter()
    for f in frames(pcm(0.05, SPEECH)):      # well under the speech floor
        seg.feed(f)
    assert seg.flush() == [], "a blip must not be emitted by flush"


def test_idle_silence_is_cleared_between_utterances():
    """Long silence must not accumulate in the buffer and clip the next word."""
    seg = EnergySegmenter()
    run(seg, pcm(1.0, SPEECH) + pcm(0.8, QUIET))
    # Several max-length windows of silence between turns.
    run(seg, pcm(9.0, QUIET))
    utts, _ = run(seg, pcm(1.0, SPEECH) + pcm(0.8, QUIET))
    assert len(utts) == 1
    secs = len(utts[0]) / 2 / IN_RATE
    assert 0.9 <= secs <= 1.9, f"idle silence leaked into utterance ({secs:.1f}s)"


def test_low_level_noise_below_raised_gate_is_ignored():
    """Raised gate: background noise (~212 rms) must not reach STT or barge in."""
    seg = EnergySegmenter()
    utts, barbs = run(seg, pcm(2.0, 300) + pcm(1.0, QUIET))
    assert utts == [], "low-level noise was emitted as an utterance"
    assert barbs == 0, "low-level noise triggered barge-in"


def test_short_loud_blip_does_not_barge():
    seg = EnergySegmenter()
    _, barbs = run(seg, pcm(0.25, SPEECH))
    assert barbs == 0, "a 0.25 s blip must not interrupt the agent"


def test_barge_in_requires_sustained_loud_speech():
    seg = EnergySegmenter()
    at = None
    t = 0.0
    for f in frames(pcm(1.0, SPEECH)):
        _, barge = seg.feed(f)
        t += FRAME_MS / 1000
        if barge and at is None:
            at = t
    assert at is not None and 0.3 <= at <= 0.4, f"sustained barge-in at {at}"


def test_barge_noise_that_fades_without_utterance_signals_barge_ended():
    """Loud noise can trip barge-in but be too short for STT; flag resume."""
    seg = EnergySegmenter()
    for f in frames(pcm(0.32, SPEECH)):
        _, barge = seg.feed(f)
    assert seg.barge_ended is False, "must not release while the noise is ongoing"
    utts = []
    for f in frames(pcm(0.8, QUIET)):
        got, _ = seg.feed(f)
        utts += got
    assert utts == []
    assert seg.barge_ended is True, "noise-triggered pause must signal resume"
    seg.barge_ended = False


def test_real_barge_with_full_utterance_does_not_signal_noise_resume():
    seg = EnergySegmenter()
    all_utts = []
    for f in frames(pcm(1.0, SPEECH) + pcm(0.8, QUIET)):
        got, _ = seg.feed(f)
        all_utts += got
    assert len(all_utts) == 1
    assert seg.barge_ended is False
