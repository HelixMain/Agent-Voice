"""Barge-in pauses speech and can resume from the exact sample."""
from agent_voice.pipeline import QueueAudioTrack, VoicePipeline


def test_barge_pause_and_resume_keeps_exact_tail():
    p = VoicePipeline.__new__(VoicePipeline)
    p.bot_name = "test"
    p.outbound = QueueAudioTrack()
    p._interrupted_pcm = b""
    p._interrupted_kind = ""
    p._speaking_kind = "reply"
    tail = b"\x11\x00" * 4800  # 0.1 s at 48 kHz s16 mono
    p.outbound.put_pcm(tail)
    dropped = p.on_barge_in()
    assert dropped > 0.09
    assert p.outbound.queued_seconds() == 0
    assert p._interrupted_pcm == tail
    assert p._interrupted_kind == "reply"
    # A noise utterance (empty STT) calls resume_interrupted: exact tail back.
    assert p.resume_interrupted() is True
    assert bytes(p.outbound._buf) == tail
    assert p._interrupted_pcm == b""


def test_noise_barge_without_utterance_auto_resumes_exact_tail():
    """Endpoint loop: sustained noise pauses speech, fades, then resumes tail."""
    import math
    import struct
    from agent_voice.pipeline import EnergySegmenter, IN_RATE

    def tone(secs, amp):
        return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * 220 * i / IN_RATE)))
                        for i in range(int(IN_RATE * secs)))

    p = VoicePipeline.__new__(VoicePipeline)
    p.bot_name = "test"
    p.outbound = QueueAudioTrack()
    p._interrupted_pcm = b""
    p._interrupted_kind = ""
    p._speaking_kind = "reply"
    tail = b"\x11\x00" * 4800
    p.outbound.put_pcm(tail)
    seg = EnergySegmenter()
    step = IN_RATE * 20 // 1000 * 2
    paused = False
    resumed = False
    # 0.32 s loud noise trips barge but is under the speech floor; quiet resets.
    for blob in (tone(0.32, 3000), tone(0.8, 40)):
        for i in range(0, len(blob), step):
            utts, barge = seg.feed(blob[i:i + step])
            if barge and p.outbound.queued_seconds() > 0:
                p.on_barge_in()
                paused = True
            elif not utts and seg.barge_ended:
                seg.barge_ended = False
                resumed = p.resume_interrupted()
    assert paused and resumed
    assert bytes(p.outbound._buf) == tail
