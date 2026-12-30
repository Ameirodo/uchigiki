"""One's own voice first: about 10 seconds of it tell the recogniser whom to listen to. Importing this file loads and opens nothing.
What is known of a voice, 192 numbers for each of a few sounds, is only in the memory, and gone when the program ends."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import sys
from threading import Lock
import time
from types import ModuleType

from uchigiki_audio import Damaged, to_16000

# The network is speaker.py of "Haas-ja v1.5 Ternary & 4bit". The weights are those of ReDimNet2-B6, as they are in Haas-ja v1.5, see NOTICE.
SOURCE_SHA = "834f1297fb855234c6aedbc445b7d263e443bb77848adb702ec58cfb56e6f02a"
VOICE = "haas-ja-speaker.safetensors"
VOICE_SHA = "7053a2048a1c630a5ddfa32164c295c63772d90142dc599b9908c81c4ac7eab0"
ENROLL_SECONDS = 10.0       # two sentences, and the OK as it will be said later


class Enrollment:
    """The first ENROLL_SECONDS that the microphone gives. Nothing here opens one."""
    def __init__(self, rate):
        if rate <= 0:
            raise ValueError("このマイクは使えません。")
        self.rate = rate
        self.size = round(rate*ENROLL_SECONDS)
        self.used = 0
        self.failed = False
        self.blocks = []
        self.lock = Lock()

    def feed(self, frames, count, flags):
        with self.lock:
            if self.failed or self.used >= self.size:
                return
            if flags or not count or count != len(frames):
                self.failed = True
                return
            count = min(count, self.size-self.used)
            self.blocks.append(frames[:count].copy())
            self.used += count

    def ready(self):
        with self.lock:
            return self.failed or self.used >= self.size

    def take(self):
        with self.lock:
            blocks, self.blocks = self.blocks, []
            if self.failed or self.used != self.size:
                raise ValueError("録音が途切れました。もう一度登録してください。")
            return blocks


def spoken(audio, frame, floor, quiet=False):
    """The frames with a voice in them, by their loudness. quiet: most of it may be the pause before and after a word or two"""
    import numpy as np
    rows = audio[:len(audio)//frame*frame].reshape(-1, frame)
    loud = np.sqrt(np.mean(rows*rows, axis=1))
    if not len(loud):
        return loud
    # One frame alone may be a click.
    usual = np.sort(loud)[-min(2, len(loud))] if quiet else np.quantile(loud, .85)
    return np.flatnonzero(loud >= max(floor, float(usual)*.12))


def between(audio, frame, voiced):
    """From the first word to the last one"""
    return audio[max(0, int(voiced[0])-2)*frame:min(len(audio), (int(voiced[-1])+3)*frame)]


def enrollment_audio(blocks, rate, least=24, quiet=False):
    """From the first word to the last one, 16000 samples a second. least: so many twentieths of a second with a voice in them"""
    import numpy as np
    if not blocks:
        raise ValueError("音声がありません。")
    wave = np.concatenate(blocks).reshape(-1)
    if len(wave) < rate*2 or not np.isfinite(wave).all():
        raise ValueError("声を十分に録音できませんでした。")
    frame = max(1, rate//20)
    voiced = spoken(wave, frame, .003, quiet)
    if len(voiced) < least or float(np.mean(np.abs(wave) >= .995)) > .04:
        raise ValueError("もう少しはっきり話してください。声が大きすぎて割れている時は、マイクから少し離れてください。")
    wave = between(wave, frame, voiced).astype(np.float32, copy=False)
    return wave if rate == 16000 else to_16000(wave, rate)


def voice_available(folder, path):
    """folder: with the files of the recogniser. path: the weights. Without them the program does not offer this."""
    return (folder/"speaker.py").is_file() and path.is_file()


def load_voice(folder, path):
    data = (folder/"speaker.py").read_bytes()
    if hashlib.sha256(data).hexdigest() != SOURCE_SHA:
        raise Damaged("speaker.py")
    with Path(path).open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != VOICE_SHA:
            raise Damaged(VOICE)
    module = ModuleType("_uchigiki_speaker")
    module.__file__ = str(folder/"speaker.py")
    exec(compile(data, module.__file__, "exec"), module.__dict__)
    return module, module.SpeakerEmbedder.load(path, "cpu")


@contextmanager
def voice_scope(module):
    """The recogniser imports speaker.py when it is told whom to listen to."""
    if "speaker" in sys.modules:
        raise RuntimeError("another speaker.py is loaded")
    sys.modules["speaker"] = module
    try:
        yield
    finally:
        if sys.modules.get("speaker") is module:
            del sys.modules["speaker"]


class Likes:
    """How the registered voice says the OK. Nobody says it twice in the same way, and never as far from the microphone: one sound of it alone would refuse
    most of what the user says. All of it is in the memory only, and gone when the program ends.
    known: the whole registration. end: the OK at its end. oks: a few since then that were surely of this voice.
    doubt: the last one, if it was refused, and when that was"""
    def __init__(self, known, end):
        self.known, self.end, self.oks, self.doubt = known, end, (), None

    def near(self, sound):
        """How far it is above the limit. Two voices that say the same words are more alike, so the OK has to be more like the OK."""
        return max(float(sound @ self.known)-.55, float(sound @ self.end)-.6)

    def keep(self, sound):
        self.oks = (*[one for one in self.oks if float(sound @ one) < .85][-3:], sound)

    def ok(self, sound):
        """-> is the OK of this voice? Whoever is refused says it again at once: the second one counts."""
        near, now = self.near(sound), time.monotonic()
        again = self.doubt is not None and near >= -.08 and now-self.doubt[1] <= 30 and float(sound @ self.doubt[0]) >= .68
        own = again or near >= 0 or any(float(sound @ one) >= .68 for one in self.oks)
        # Only what is like the registration itself: so it never moves away to another voice.
        if near >= .08 or again and near >= -.03:
            self.keep(sound)
        self.doubt = (sound, now) if not own and near >= -.08 else None
        return own

    def trust(self):
        """The user has entered the text by hand after the OK for it was refused."""
        if self.doubt is not None and self.near(self.doubt[0]) >= -.03:
            self.keep(self.doubt[0])
        self.doubt = None


def make_profile(assets, blocks, rate):
    """-> (speaker.py, what the recogniser is told and sentences are compared with, the network, Likes)"""
    module, network = assets
    audio = enrollment_audio(blocks, rate)       # 16000 samples a second
    size, long = len(audio), len(audio) >= 5.5*16000
    first = network.embed(audio[:80000] if long else audio)
    near = lambda at: float(network.embed(audio[at-19200:at]) @ first)
    # The recording goes on after the last word: there may be a noise, a video or somebody else. The voice ends where a second of it is like the beginning.
    tail = list(range(size, max(88000, size-64000)-1, -4800)) if long else [size]
    while tail and near(tail[0]) < .55:
        del tail[0]
    # Is there still something else in that second? Then it gets more and more like it.
    for _ in range(3):
        if len(tail) > 1 and near(tail[1]) > near(tail[0])+.02:
            del tail[0]
    end = tail[0] if tail else None
    # Nothing like it at all in the last seconds: then only the beginning is surely of the user.
    audio = audio[:end or (80000 if long else None)]
    # The OK is at the end. Without it a sentence of somebody else is less like what is left.
    known = module.validate_voiceprint(network.embed(audio[:-38400]) if long and end else first)
    whole = network.embed(audio)
    return module, known, network, Likes(whole, network.embed(audio[-38400:]) if end else whole)


def voice_heard(audio, profile, threshold=.52, near=None, search=False, pause=False):
    """audio: 16000 samples a second. False for a longer passage that is clearly of somebody else. None: too short, the recogniser decides.
    near: the second where the last word ended, if that is known. The look there comes first, one takes a tenth of a second.
    search: a video goes on, and a short word is to be found in it. In a long piece the video would outweigh it.
    pause: the words are complete. Then a short passage may be an OK, and that is compared in another way: "OK" for such a one that is not of the voice"""
    if len(audio) < 16000*1.2:
        return None
    _, known, network, _ = profile
    frame, width, step = (800, 19200, 11200) if search else (800, 38400, 25600)
    voiced = spoken(audio, frame, .001, True)
    if len(voiced) < 24:
        return None
    region = between(audio, frame, voiced)
    last = max(0, len(region)-width)
    # All of it: one's own words may follow minutes of a video.
    places = [*range(0, last, step), last]
    if near is not None:
        there = near*16000-width-max(0, int(voiced[0])-2)*frame
        places.sort(key=lambda at: abs(at-there))
    if any(float(network.embed(region[at:at+width]) @ known) >= threshold for at in places):
        return True
    return "OK" if pause and len(region) <= 16000*3.2 else False


def command_voice_matches(clip, rate, profile):
    """Whether the spoken OK is of this voice"""
    _, _, network, likes = profile
    try:
        audio = enrollment_audio(clip, rate, 6, True)      # The pause around it may take ten seconds.
        if len(audio) <= 5*16000:
            return likes.ok(network.embed(audio))
    except (ValueError, RuntimeError):
        pass
    likes.doubt = None
    return False


def doubted(profile):
    """The last OK was refused, but it is like the voice: said again it counts."""
    return profile[3].doubt is not None


def trust(profile):
    profile[3].trust()


def forget(profile):
    """The text of the refused OK is gone."""
    profile[3].doubt = None
