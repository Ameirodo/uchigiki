import functools
import json
import math
import unicodedata
import ctypes as C
from ctypes import wintypes as W
import sys
try:
    from uchigiki_audio import Damaged, MODEL, load_engine, recognize, katakana, hiragana, abbreviated, LETTERS
    from uchigiki_windows import Windows, Handoff, Paste, UNSEEN, reader
    from uchigiki_voice import Enrollment, ENROLL_SECONDS, VOICE, command_voice_matches, doubted, forget, load_voice, make_profile, trust, voice_available
    from uchigiki_system import Again, Rescue, Seen, microphone_denied, note_error, only_one, tell as tell_user
except (ImportError, SyntaxError) as _exc:
    if __name__ != "__main__":raise
    # Without this nothing at all would happen: there is no window yet, and nobody sees what Python writes.
    C.WinDLL("user32").MessageBoxW(None,f"打聞 のプログラムのファイルが足りないか、壊れています（{getattr(_exc,'name',None) or type(_exc).__name__}）。\nもう一度インストールしてください。設定と辞書は残ります。","打聞",0x10010)
    sys.exit(1)
import os
from pathlib import Path
import queue
import re
import threading
import time

# Another program may have set these for the whole computer. The Tcl of this Python would then look for its files in there.
for _name in ("TCL_LIBRARY","TK_LIBRARY"):os.environ.pop(_name,None)

VERSION = "1.0.0"
ROOT = Path(__file__).resolve().parent
WM_HOTKEY, NOREPEAT = 0x312, 0x4000
MAX_SECONDS = 3600   # one recording. Silence ends it much earlier
# Stay under the model's 30-second internal split limit.
MAX_CHUNK_SECONDS = 28
SOFT_SPLIT_SECONDS = 22
SPLIT_TAIL_BLOCKS = 60  # The last three seconds of speech, maybe an OK, belong to what comes behind a forced rollover.
IDLE_SECONDS = 75
DEFAULT_PAUSE = 3.0
PAUSES = (1.5, 2.0, 3.0, 4.0, 5.0, 6.0, 8.0)
BLOCKS_PER_SECOND = 20
DRAFT_STEP = 0.32
LOOK_AROUND = 1.0           # seconds
CONNECT_SECONDS = 300       # so long it waits for another microphone
WORDLESS_STEP = 0.8
WORDLESS_MIN_BLOCKS = 48
PRE_ROLL_BLOCKS = 42      # so much from before the first loud sound is kept: a word may begin softly, or stand alone
LEAD_BLOCKS = 7           # and so much of the silence before the first sound of all
TAIL_BLOCKS = 10          # so much of the end of a pause belongs to the sentence that follows
HUSH_BLOCKS = 6
HUM_BLOCKS = 25
LATER_BLOCKS = 30
DRAFT_MIN_BLOCKS = 8
DRAFT_WINDOW_BLOCKS = 160

# As the recogniser writes it. No two ways to read the beginning: ああああ may be long. Of a deep voice it makes OKで入れていいよ, オケ入れていいよ or 桶入れていいよ.
_OK_SAID=re.compile(
    "(?:はい|うん|よし|じゃ|では|えっと|ええと|えーと|あ)*"
    "(?:ok(?:ay)?|お(?:ー|っ|う)?け(?:ー|い)?|オ(?:ー|ッ|ウ)?ケ(?:ー|イ)?|桶)(?:として|して|です|で|へ)?"
    "(?:(?:入れて|いれて|入力して|にゅうりょくして)も?(?:いい|良い|よい)(?:です)?よ?ー*"
    "|(?:入力欄|にゅうりょくらん)[にへ](?:入れ|いれ)[るて])")
FIRST_SIGNAL="OK、入れていいよ"
_BREAKS=re.compile(r"[\s、。,.!！?？・…]+")
# What somebody says before a signal without meaning anything by it
_WELL=re.compile("(?:はい|うん|よし|じゃあ?|では|えっと|ええと|えーと|あっ?|ok(?:ay)?|オ[ーッ]?ケー|お[ーっ]?けー)*")
_IS_ASKED=re.compile(r"[?？][\s、。」』]*$")
def how_said(text):
    """In hiragana, as far as Windows tells it, word for word"""
    return [said for _,said,_ in reader.words(text.replace("良い","いい")) or ((text,text,True),)]
def one_sound(kana):
    """of one word. The い of 送っていいよ does not make the て before it longer."""
    key=katakana(_BREAKS.sub("",unicodedata.normalize("NFKC",kana)).casefold())
    return sound(re.sub("オ[ーッウ]?ケ[ーイ]?|ok(?:ay)?","オケ",key).replace("イイ","ヰ")).replace("ヲ","オ")
def signal_key(sounds):
    """What counts of the sounds of the words: 確定です。 and 確定です, オッケー and OK, OKで入れて and OK、入れて, 竿入れて and 差を入れて are one.
    How long a vowel is, and a small ッ at the end, the recogniser writes as it likes. Of a short word that is too much: 投稿 is no とこ."""
    key=re.sub("^オケ(?:トシテ|シテ|デス|デ|ヘ)?(?=.)","オケ","".join(sounds).replace("イイ","ヰ")).rstrip("ッー")     # Windows takes いい for one word or for two
    key=re.sub("オオ+","オ",key)       # 入力お願いします is often written 入力をお願いします
    short=key.replace("ー","")
    return short if len(short)>=4 else key
def signal_sound(text):return signal_key(map(one_sound,how_said(text)))
def signal_letters(text):
    """As many as somebody says one after the other: に ゅう りょ く is four, OK is おーけー"""
    kana=re.sub("ok(?:ay)?","オーケー",katakana(_BREAKS.sub("",unicodedata.normalize("NFKC","".join(how_said(text)))).casefold()))
    return len(re.sub("[ャュョァィゥェォヮ]","",kana))
def signal_text(text):
    """Words of the user, or of the recogniser, as they stand in the list. A question keeps its mark."""
    words=re.sub(r"\s+"," ",re.sub(r"[\x00-\x1f\x7f-\x9f]"," ",text)).strip(" \u3000、。,.!！?？・…「」『』")[:59].rstrip()
    return words+"？" if words and _IS_ASKED.search(text) else words

class Signals:
    """The words that enter a text. The user may choose them. phrases: at least one, the first one is told on the screen"""
    MOST,LONGEST,SHORTEST=5,16,3
    def __init__(self):self.phrases=(FIRST_SIGNAL,)

    def set(self,phrases):
        # One step for the thread that is comparing just now.
        self.phrases=tuple(phrases)[:self.MOST] or (FIRST_SIGNAL,)

    def trouble(self,text):
        """Why these words cannot be one. Empty: they can"""
        clean=_BREAKS.sub("",text)
        if not re.search(r"\w",clean):return "合図にする言葉を入れてください。"
        if _WELL.fullmatch(unicodedata.normalize("NFKC",clean).casefold()) and not re.fullmatch("ok(?:ay)?|オ[ーッ]?ケー|お[ーっ]?けー",unicodedata.normalize("NFKC",clean).casefold()):
            return "話し始めにも言う言葉なので、合図には使えません。"
        if signal_sound(text).replace("ー","") in {signal_sound(one).replace("ー","") for one in ("はい","うん","よし","じゃあ","では","えっと","あっ")}:return "話し始めにも言う言葉なので、合図には使えません。"
        many=signal_letters(text)
        if many<self.SHORTEST:return "短すぎて、聞き分けられません。3文字以上の言葉にしてください。"
        if many>self.LONGEST:return "長すぎます。3秒くらいで言える言葉にしてください。"
        same=next((one for one in self.phrases if signal_sound(one)==signal_sound(text)),FIRST_SIGNAL if ok_said(text) and FIRST_SIGNAL in self.phrases else None)
        # The recogniser writes これでいいよね？ for what the user has typed without the mark: that one takes its place.
        if same and (same==FIRST_SIGNAL or not _IS_ASKED.search(text) or _IS_ASKED.search(same)):return f"「{same}」は、もう合図になっています。"
        return f"合図は{self.MOST}つまでです。使わないものを消してください。" if len(self.phrases)>=self.MOST and not same else ""

    def starts(self,text):
        """Where one of the user's own begins that stands at the end of this text"""
        # 送っていい？ asks somebody else, unless the signal is a question itself.
        asked=_IS_ASKED.search(text)
        own=[one for one in self.phrases if one!=FIRST_SIGNAL and (not asked or re.search("(?:？|か|かな|かい|かしら|よね|でしょう?)$",one))]
        if not own:return ()
        sounds={signal_sound(one) for one in own}-{""}
        letters=lambda text:_BREAKS.sub("",unicodedata.normalize("NFKC",text)).casefold()
        written={letters(one) for one in own}
        tail,most=text[-60:],max(map(len,sounds),default=0)+6
        base=at=len(text)-len(tail)
        # As it is written, also inside of what Windows takes for one word
        found={base+i for i in range(len(tail)) if letters(tail[i]) and letters(tail[i:]) in written}
        places=[]
        for shown,said,_ in reader.words(tail.replace("良い","いい")) or ():
            places.append((at,said));at+=len(shown)
        kana=[]
        for at,said in reversed(places):
            kana.insert(0,one_sound(said))
            # What adds nothing belongs to the text before it: the ー of 行くよー、確定です。
            if kana[0].strip("ー") and signal_key(kana) in sounds:found.add(at)
            if len("".join(kana))>most:break
        return found

SIGNALS=Signals()
def ok_said(value):
    key=unicodedata.normalize("NFKC",value).casefold()
    return bool(_OK_SAID.fullmatch(re.sub(r"[\s、。,.!！・…]+","",key)))
def signal_in(text):
    """-> does a signal begin at this place, and is nothing else behind it? はい and よし may stand before it."""
    usual,own=FIRST_SIGNAL in SIGNALS.phrases,SIGNALS.starts(text)
    def here(at):
        return usual and ok_said(text[at:]) or at in own or any(at<there and bool(_WELL.fullmatch(_BREAKS.sub("",text[at:there]).casefold())) for there in own)
    return here
def last_signal(text,here):
    size=len(text)
    return next((at for at in range(size-1,max(-1,size-60),-1) if text[at] not in "、。,.!！?？・… \u3000" and here(at)),None)
def which_signal(text):
    if FIRST_SIGNAL in SIGNALS.phrases and ok_said(text):return FIRST_SIGNAL
    said=signal_sound(text)
    return max((one for one in SIGNALS.phrases if said.endswith(signal_sound(one))),key=len,default="")
# Behind these a sentence goes on, also after a break: 空いてるから入れていいよ。 できるだけ早く、お願いします。
_LEADS_ON=re.compile("(?:から|けれ?ども?|ので|のに|たら|れば|(?<!さよう)なら|[いだす]し|く)$")
_HANGS=re.compile("(?:[をはへ]|[えけげせてねべめれ]ば|(?<![うくぐすつぬぶむるただい])が|(?:お手数|恐れ入ります|申し訳(?:ありません|ございません)|すみません)(?:です)?が|(?<![うくぐすつぬぶむるたいな])の"
    "|(?<![うくぐすつぬぶむるの])(?<!確か)(?<!本当)(?<!ほんと)に|として|に[関対]して|(?:[早速良よ]|(?<!よろ)(?<!宜)し)く|(?:さん|ちゃん|君|(?<![んい])(?<!まじ)(?<!マジ))で"
    "|(?<!か)(?<!けど)(?<!どう)も|(?:[一-龥0-9０-９ァ-ヶー]|さん|ちゃん)(?:から|まで|だけ|と)|のほど)$")
# Behind a break these are the end of a sentence too: 今日はもう寝る、確定です。
_OVER=re.compile("(?:(?<=[一-龥][こそもぼごの])う|(?<=[一-龥よろおらまかがなさと])う|(?<=[ぁ-ゖ一-龥])[ぐすつぬぶむる]|(?<=[ぁ-ゖ一-龥][しなたよろ])い|(?<=[一-龥])い|(?<=[行書聞着働動届])く)$")
# Behind た and ない goes on what they tell more about, as long as there is no break: それは思い切った決定です。
_TELLS_MORE=re.compile("(?:(?<!まし)(?<!でし)た|んだ|ない|たい|ほしい|欲しい|(?<=[一-龥])かな|いよいよ)$")
# Many sentences end with these.
_COMMON=re.compile("お願い|おねがい|よろしく|宜しく|ください|下さい|以上|どうぞ|ありがとう")
# Nobody says OK、送って for anything else. But 準備はOKです。
_SURE=re.compile("(?:ハイ|ウン|ヨシ|ジャア?)*オケ(?!デ|ダ|$)")
def signal_fits(before,signal):
    """May a signal stand behind these words? Nobody says OK、入れていいよ for anything else. Other words may be the end of the sentence itself:
    次の会議は15日、確定です。 この画像を開いて、貼り付けて。 So the sentence before them has to be over."""
    if ok_said(signal) or _SURE.match(signal_sound(signal)):return ended(before,False)
    said,words=before.rstrip("、, \u3000"),signal_text(signal)
    if said.rstrip("」』）)")[-1:] in tuple("。．.!！?？"):return True
    broken,end=said!=before,said[-60:]
    if broken and (_OVER.search(end) or re.search("(?:よろし|宜し)く$",end) and not _COMMON.match(words)):return True
    if _LEADS_ON.search(end) or end.endswith("いよいよ"):return False
    # 内容を確認して、送信します。 Nearly everything goes on behind て.
    if re.search("[てで]$",end):return broken and ended(before) and bool(re.search("(?:確定|これで(?:いい|OK))です$|^これで|^ここまで",words))
    return ended(said,False) and (broken or not _TELLS_MORE.search(end))
def signal_rests(body,signal):
    """The signal was said for itself, after a pause. Is it the rest of a sentence? 見積書の送付を | お願いします。 A name or a number may be a whole text."""
    said=body.rstrip("、, \u3000")[-60:]
    if not said or ok_said(signal) or _SURE.match(signal_sound(signal)):return False
    if _COMMON.match(signal_text(signal)):return not ended(said,False)
    return bool(_HANGS.search(said)) and not _FINISHED.search(said)
def voice_ok(value):
    """Is this a signal and nothing else?"""
    return bool(value) and signal_in(value)(0)
def signal_takes(text):
    """How many seconds the signal at the end of a text takes, at the usual speed and slowly"""
    at=last_signal(text,signal_in(text))
    if at is None or ok_said(text[at:]):return 1.6,2.0
    many=signal_letters(text[at:])
    return max(0.7,many*0.16),max(1.0,many*0.2)

# Right behind these words a sentence is over, although the recogniser has heard no break: 送ってくださいok入れていいよ。
_FINISHED=re.compile("(?:です|ます|ません|でしょう?|ましょう|ください|下さい|ね|よ|かな|[よだた]な|いいな|[一-龥]いな|[るいただ]わ|[くすぐる]ぞ|[だた]っけ|じゃん|なきゃ|なくちゃ|(?<=[^\\Wは])るか"
    "|ほしい|欲しい|(?<!だい)たい|ない|お願い|と思う|(?<![まな])た|(?<![また])だ|(?<![そと])(?<!に[関対])して|おいて|くれ"
    "|(?<=\\w\\w)けれ?ども?|(?<=\\w)(?:だ|です)から|(?:ます|(?<!な)た|[るい])から"
    "|了解|大丈夫|なるほど|また明日|おやすみ|お疲れ(?:様|さま)|こんにちは|こんばんは|さようなら)[かねよーぁ]*$")
# Behind these it goes on, also after a break: 合図の言葉は、OK、入れていいよ。 そして、OK、入れていいよ。 A name is no sentence: 葵、OK、入れていいよ。
_UNFINISHED=re.compile("(?:[はをへば]|(?<![るす])(?<![^な]た)(?<!ない)の|(?<!です)(?<!ます)(?<!ません)(?<!でしょう)(?<!ない)(?<![だた])が|(?<!よう)(?<![うくぐすつぬぶむるたいな]の)に"
    "|(?<!こ)(?<!ない)と|(?<!か)(?<!けど)(?<!けれど)も|(?<!い)や|[なたち]ら|(?<![んいの])で|として|に[関対]して|ながら|(?<=[うくぐすつぬぶむるたい])(?:とき|時|後|場合)|(?:では|じゃ)なくて?"
    "|(?<!お)もう|だいたい|ほぼ|絶対|(?<=[^の]は)全部|さん|くん|君|ちゃん|様"
    "|(?:^|[。!！?？]|[．.](?![0-9０-９A-Za-z]))[ \u3000]*(?:.{0,2}|(?!もう[一-龥]|.{0,3}[一-龥れ][はも][一-龥ァ-ヶ]).{0,5}(?<![るうくすつぬむぐぶいただてで])(?<!から)"
    "|[ァ-ヶー一-龥々A-Za-z0-9・]{0,12}|(?:ねえ|ねぇ|おい|おーい|やあ)[、, \u3000]*[ァ-ヶー・]+)"
    "|(?:^|[。．.!！?？、, \u3000])(?:あなた|そして|それで|それから|だから|ですから|なので|ですので|だって|ただし|しかし|したがって|つまり|続いて|とにかく|もちろん))$")
def ended(text,broken=True):
    """Is this the end of a sentence? broken: the recogniser has heard a break behind it. It writes 。 or 、 or a blank there."""
    said=text.rstrip("、, \u3000")
    if said[-1:] in tuple("。．.!！?？"):return True
    text,said=text[max(0,len(said)-60):],said[-60:]        # its end is enough, and a long text costs no time
    return bool(_FINISHED.search(said) or (broken or said!=text) and not _UNFINISHED.search(said))
def split_ok(text):
    """-> what was said before the OK, and whether there is one. It stands behind a whole sentence at the end: 送ってください。OK、入れていいよ。"""
    rest,found,before=text,False,""
    while rest:
        here=signal_in(rest)
        short=last_signal(rest,here)
        if short is None:
            if here(0) and not found:return "",True
            return rest,found
        # はい、OK、入れていいよ。 is one of them. はい。 may be an answer: that is a text.
        first=max(0,short-20,*(m.end() for m in re.finditer("[。．.!！?？][ \u3000]*",rest[:short])))
        at=next((at for at in range(first,short+1) if here(at) and rest[at-1:at+2]!="てよし" and (at==0 or signal_fits(rest[:at],rest[at:]))),None)
        # Another one before it is a sentence of the text: これを直してください。お願いします。OK、入れていいよ。
        this=which_signal(rest[at:]) if at is not None else ""
        if found and this not in (before,FIRST_SIGNAL):return rest,True
        before=this
        if at is None:return rest,found
        rest,found=rest[:at],True
        if rest.rstrip("、, \u3000")[-1:] not in tuple("。．.!！?？"):rest=rest.rstrip("、, \u3000")
    return "",found

class Before(str):
    """The words before an OK, with what was found in their sound."""
    def __new__(cls,text,heard):
        value=super().__new__(cls,text)
        # The sound of a word may reach into the 、 behind it, which is left out.
        value.hits=[(*hit[:3],min(hit[3],len(text))) for hit in getattr(heard,"hits",None) or () if hit[2]<len(text) and not str(heard)[len(text):hit[3]].strip("、, \u3000")]
        value.failed=getattr(heard,"failed",False)
        return value

class SpokenPhrase(str):
    """Carry whether final ASR text may be tidied before entering the editor."""
    def __new__(cls,text,can_cleanup=False):
        value=super().__new__(cls,text)
        value.can_cleanup=can_cleanup
        return value


# Common concrete nouns and short compounds with a familiar common-noun suffix,
# not every Japanese-looking token. Two appearances cannot disambiguate emphasis.
_COMMON_RESTART_TERM=(
    r"入力欄|貼り付け先|資料|文章|書類|報告書|端末|画面|設定|内容|結果|文書|情報|"
    r"画像|写真|動画|音声|録音|会議|予定|項目|番号|見出し|文字|説明|携帯電話|"
    r"[一-龯][一-龯ぁ-ゖ]{0,7}(?:欄|画面|資料|書類|報告書|説明書|申請書|文書|"
    r"端末|項目|番号|画像|音声|結果|設定|内容|用紙|記録|計画|時刻|日時|入力先)"
)
_RESTARTS=re.compile(
    r"^(?P<prefix>[ 　]*(?:(?:えっと|あの|ええと)[ 　]*、[ 　]*)?)"
    r"(?P<term>"+_COMMON_RESTART_TERM+r")"
    r"(?P<copies>(?:[ 　]*、[ 　]*(?P=term)){2,})"
)
_LITERAL_SIGNS=re.compile(
    r"""[\x00-\x1f\x60「」『』“”‘’"'〈〉《》【】\[\]（）():：!?！？]"""
    r"|繰り返|くり返|くりかえ|復唱|反復|連呼|読み上げ|唱え|合図|コマンド"
    r"|列挙|箇条書き|順番|順に|並べ|ずつ|そのまま|別々|一つずつ|全部|すべて"
    r"|(?:[0-9０-９一二三四五六七八九十百千万]+|何|数)(?:回|度|連続)"
)
_ACTION_TAIL=re.compile(r"^(?:を|が|に|へ|で|は|から|まで)(?=[^ 　、。])")
def tidy_repeated_opening(text):
    # Do not normalize punctuation, whitespace or the surviving phrase itself.
    if _LITERAL_SIGNS.search(text):
        return text
    hit=_RESTARTS.match(text)
    if hit is None:
        return text
    tail=text[hit.end():]
    if tail.strip() not in ("","。") and not _ACTION_TAIL.match(tail.lstrip(" 　")):
        return text
    return hit["prefix"]+hit["term"]+tail


class ReviewBoundary:
    """Compare capture times to editor revisions, never to decode completion."""
    def __init__(self):
        self.expected = ""
        self.edited = False
        self.edit_at = self.changed_at = float("-inf")
        self.waiting = []
        self.frozen = None

    def observe(self, visible, now=None):
        if self.frozen is None and visible != self.expected:
            self.expected = visible
            self.edited = True
            self.edit_at = self.changed_at = time.monotonic() if now is None else now

    def before_edit_phrase(self,visible,recognized):
        self.observe(visible)
        if (not self.edited and self.frozen is None
                and isinstance(recognized,SpokenPhrase) and recognized.can_cleanup):
            return tidy_repeated_opening(recognized)
        return recognized

    def incoming(self, visible, recognized, started=None):
        self.observe(visible)
        if not recognized or self.frozen is not None:
            return None
        if self.edited and (started is None or started <= self.edit_at):
            self.waiting.append(recognized)
            return None
        return self.include(visible, recognized, started)

    def voice_ready(self, visible, clip):
        """An OK is for everything that was said before it, also when that has not been written yet.
        What the user changes by hand has to stand there before the OK begins."""
        self.observe(visible)
        return (self.frozen is None and not self.waiting and clip.paused and bool(visible.strip())
                and (clip.started if clip.ok_at is None else clip.ok_at) >= self.changed_at + 0.35)

    def freeze(self, visible):
        if self.frozen is None:
            value = self.approved(visible)
            if value:
                self.frozen = value
        return self.frozen or ""

    def include(self, visible, recognized, started=None):
        """started: when these words were said. The sentences come one after the other, so the next OK was said after them."""
        if self.frozen is not None:
            return self.frozen
        if started is None:
            self.changed_at = time.monotonic()
        self.expected = visible + follows(visible, recognized) + recognized
        return self.expected
    def take_waiting(self):
        result = functools.reduce(lambda a,b:a+follows(a,b)+b, self.waiting, "")
        self.waiting.clear()
        return result
    def approved(self, visible):
        self.observe(visible)
        if not visible.strip():
            return ""
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]",visible):
            raise ValueError("本文に貼り付けられない制御文字があります。本文を確認してください。")
        try:
            visible.encode("utf-16-le")
        except UnicodeError:
            raise ValueError("本文に不正な文字があります。") from None
        return visible

def safe_text(value, limit=4000):
    # Emit text only: no tabs, line breaks, control keys or formatting commands.
    cleaned=re.sub(r'[\x00-\x1f\x7f-\x9f]+', ' ', value).strip()
    return cleaned if limit is None else cleaned[:limit]

# ---- the dictionary: how a word is recognised in a text ----
#
# A registered word is written wherever it is said, and nowhere else. The recogniser writes no spaces,
# and it writes a name as it likes: まいりん, マイリン, 舞りん, 舞凛. Two things decide:
#   the letters   the reading stands there, and what is around it is not a part of the same word
#   the sound     something else was written there, but the reading fits to what was heard (uchigiki_audio.spot)

def script(c):
    """h hiragana, k katakana, c kanji, a letters, d digits, - signs and blanks"""
    if "ぁ"<=c<="ゖ" or c in "ゝゞ":return "h"
    if "ァ"<=c<="ヺ" or c in "ーｰヽヾ" or "ｦ"<=c<="ﾟ":return "k"
    if "一"<=c<="鿿" or c in "々〆ヶ" or "㐀"<=c<="䶿" or "豈"<=c<="﫿" or c>"\uffff" and c.isalpha():return "c"
    return "a" if c.isalpha() else "d" if c.isdigit() else "-"

def flat(text):
    """The letters of a text without blanks, dots, width, case and the two kinds of kana.
    -> key, and for each of its letters where it begins and ends in the text"""
    key=[];begin=[];end=[];i=0
    while i<len(text):
        c,j=text[i],i+1
        if c in " \u3000・":
            i=j
            continue
        if "ｦ"<=c<="ﾝ" and text[j:j+1] in ("ﾞ","ﾟ"):
            both=unicodedata.normalize("NFKC",text[i:j+1])
            if len(both)==1:c,j=both,j+1
        for x in katakana(unicodedata.normalize("NFKC",c).casefold()):
            key.append(x);begin.append(i);end.append(j)
        i=j
    return "".join(key),begin,end

_LONG={c:vowels for row,vowels in (("アカガサザタダナハバパマヤャラワァ","ア"),("イキギシジチヂニヒビピミリィ",""),
    ("ウクグスズツヅヌフブプムユュルゥヴ","ウ"),("エケゲセゼテデネヘベペメレェ","エイ"),("オコゴソゾトドノホボポモヨョロヲォ","オウ")) for c in row}
_VB=re.compile("ヴ([ァィェォ]?)")
def plain_b(key):
    """デヴィン -> デビン"""
    return _VB.sub(lambda m:"ブバビベボ"[" ァィェォ".index(m[1] or " ")],key)

def sound(key):
    """ユウマ is said like ユーマ, ユヅキ like ユズキ. The length stays the same."""
    out=[];before=""
    for c in key.translate(str.maketrans("ヂヅ","ジズ")):       # を is a particle and never the end of a long オ
        if before and c in _LONG.get(before,""):out.append("ー")
        else:
            out.append(c)
            if c!="ー":before=c
    return "".join(out)

_KANJI=re.compile("[一-龯々]")
def distance(a,b):
    row=list(range(len(b)+1))
    for i,x in enumerate(a,1):
        before,row[0]=row[0],i
        for j,y in enumerate(b,1):before,row[j]=row[j],min(row[j]+1,row[j-1]+1,before+(x!=y))
    return row[-1]

# What follows a name directly.
TAIL=("さん ちゃん くん さま どの んち んとこ っち だ だし だよ だね だった だって だっけ だったら だろ だろう だけど だから だけ で でした でしょ でしょう でして です ですし でも では じゃ じゃん "
      "に にも には にて にゃ の のに ので は が も を や やら やん やで やねん やろ やけど やから やな やわ か かな かも かしら から まで へ と とか とも とは って ってば ってさ ってね ったら っていう っぽ っぽい "
      "っぽく っす ばかり ばっかり ばっか しか さえ すら こそ くらい ぐらい ほど など なんか なんて なんぞ なら なの なん な なり みたい らしい らしく らしか ぽい ぽく きゅん より ね ねえ "
      "ねー よ よね よー さあ わ ぞ ぜ どころ ずつ つき いわく いがい たち ら によ につ にとっ において として という").split()
# What begins after a name without a particle.
START=("これ それ あれ どれ この その あの どの ここ そこ あそこ どこ こう そう ああ どう こっち そっち あっち どっち こちら そちら どちら こんな そんな あんな どんな なに なん なぜ "
       "だれ いつ いくつ いくら もう もし もっと もちろん まだ また まず まあ まじ ほんと ちょっと ちゃんと ちょうど やっぱ やはり たぶん たしか とりあえず とても とにかく ずっと "
       "すぐ すご すこし ぜんぜん ぜんぶ ぜひ きっと けっこう かなり なんで なるほど できれば いま いつも いちばん いっしょ いろいろ あとで さっき さすが しっかり ゆっくり はやく "
       "はやめ みんな わたし ぼく おれ うち きみ あなた おまえ たとえば おはよ おやすみ おつかれ おねがい おめでとう ありがと ごめん すみません こんにち こんばん ただいま おかえり "
       "よろしく はい うん ううん ええ いや うーん えっと えー あー あっ おー ほら やあ よし いる いない いた いて おった おらへん ある ない なかっ あった あり でき わか やって やった やる やり やろう "
       "やめ みて みた みる みせ きて きた くる こない いって いった いく いけ くれ ください もらっ あげ おしえ たすけ がんば まかせ まって もって つかっ うごい つくっ かえっ たのむ "
       "おいで めっちゃ めちゃ ちゃう ひとり だいじょうぶ だいすき すき きらい ねむ こわ おもしろ むずかし おなか かっこ さいこう げんき ひま おそ すてき いら おら おる ひど えぐ おばあ おじい おばさん おじさん おにい おねえ おかあ おとう にいさん ねえさん はじめ つづけ おわ よんで よぶ どうぞ どうも どうし いい よく かわい えらい うるさい おかし うまく うまい いかが あと やば うれし たのし つよ やさし ほしい むり だめ").split()
# What stands before a name.
HEAD=("は が を に へ と の も で や か ね よ な し から まで より って とか だけ など ば て たら ても でも とも には では とは へは にも ねえ ねー ねぇ ねえねえ ねぇねぇ あの えっと なんか じゃあ じゃ "
      "そして あと もう まず だから さっき んー うーん うん それで それから やっぱり やっぱ たぶん とりあえず ちなみに ていうか そういえば まあ あっ ああ はい いや いやいや ほら せっかく "
      "もし ただ とくに きのう きょう いま あした これ それ あれ この その おい おー えー さあ ところで もしかして もちろん きっと ちょっと また まだ").split()
# Words that begin like a name and go on like what follows one.
LONGER=("えーと えーっと さらに まさに まことに たまに かりに ときに とくに つねに すぐに ついに ともに なおも なおさら まさか まれに さきに いまに べつに じつに いかに あやとり あやふや あやかり あやかる "
        "あやかっ そらさ そらし そらす そらせ そらぞらし そらんじ うみだ うみお まいど まいご ゆいいつ ゆいしょ せいとん せいとかい れんがづくり れんがの れんがを れんが造 れんらく "
        "れんしゅう はるかかなた あきらめ あきらか さきほど たくさん みなさん おくさん にいさん ねえさん とうさん かあさん じいさん ばあさん おじさん おばさん いくら なおす なおし "
        "はならない はならぬ はならず はならなかった はなりません はなさ はなし はなす はなせ はなれ レンガ かなり かなう かなえ かなし りんご りんじ はるばる ゆうがた ゆうべ そうだん こうかん せいうち りんぎ りんり").split()
# As it is heard, this is an everyday word. As a name it needs a sign from what follows, or from the sound.
COMMON=set("""愛 藍 合い 会い 相 哀 青い 青葉  明かり 灯り 灯 秋 空き 飽き 開き 明 朝 麻 浅 朝日  東 明日  歩み 歩む 案 泉 一課 苺 糸 意図 祈り 息吹 歌 唄 海 産み 生み 膿 梅 埋め
英 絵馬 笑み 襟 音 会 回 階 貝 買い 界 飼い 下位 解 甲斐  香り 薫り 香る 薫る 書ける 欠ける 賭ける 駆ける 掛ける 霞 仮名 叶え 彼方 奏で 要 可憐 菊 聞く 絆 希望 今日 京 強 教 境 霧 切り 桐
系 計 刑 軽 件 県 剣 券 軒 圏 弦 元 源 現 原 項 校 効 稿 港 功 甲 高 心  事 琴 小鳥 木の葉   先 咲き 咲く 策 柵 作 昨 桜 幸 五月 砂糖 悟る 皿 更 沢 塩 潮 式 四季 指揮 静か 雫
忍ぶ 週 集 周 州 衆 旬 順 準 賞 章 商 症 小 省 証 上 状 条 新 芯 真 人 陣 進む 鈴 性 製 正 姓 生 背 生徒 層 僧 総 空 大地 台地 第一 大河 大使 大志 太陽 宝 炊く 卓 宅 焚く 巧み 匠 竹 丈
助け 但し 正しい   地下 近  月 付き 椿 翼 蕾 鉄 点 店 天 塔 党 棟 等 通る 透る 時 友 共 直  凪 渚 夏 七 並み 波 並 二個 虹 二次 二時 望み 望む 登る 上る 昇る 初め 始め 葉月 花 鼻 
花火 春 貼る 張る 遥か 春日 光 光る 瞳  日向 響き 姫 日和 風 封 風化 文 踏み 冬 兵 塀 星 干し 欲し 蛍 毎 枚   魔王 誠 街 町 待ち 松 待つ 祭り 祭 守る 護る 眉 繭  岬 水木 道 未知 蜜 密
緑 港 南 実り 実る 稔る 見張る  未来 見る 名 命 健忘 姪 恵み 巡る 燃え 萌え 紅葉 桃 森 盛り 大和  結い 言い 言う 夕 優 有 結う 勇気 有機 夕日 床 雪 行き 柚子 豊か 夢 百合 用 様 洋 曜 酔う
吉野 夜 寄る 雷 来 蘭 欄 乱 理科 陸 率 律 龍 竜 流 量 寮 両 料 漁 領 良 輪 林 類 塁 例 礼 零 霊 冷 連 練 六 和歌 若葉 若菜 枠 湧く 沸く 渡る 水 火 木 金 土 日 山 川 田 谷 石 橋 島 森 北 西 前 中 下
内 外 紙 声 色 形 数 他 誰 何 物 者 所 方 家 店 車 本 字 絵 目 手 足 口 耳 顔 頭 体 腹 風 雨 晴れ 雲 池 丘 浜 滝 畑 庭 道 駅 席 咳 縞 堀 巻 薪 缶 管 斧 今 昔 後 次 前 横 奥 底 角 隣 側 辺 間 夫 妻 父 母 兄 弟 姉 妹
子 娘 息子 孫 親 皆 僕 私 俺 君 新しい 古い 早い 高い 安い 長い 短い 大きい 小さい 多い 少ない 良い 悪い 大 台 代 回 会 名前 部屋 本当 全部 自分 最初 最後 一番 二番 今年 去年 来年 今月 来月 先月 今週 来週 先週
そう こう よう どう ああ いう ゆう なお まだ もう はい うん いま きょう ここ そこ あそこ みな みんな なに なん だれ まあ まま とき こと もの ひと ほか あと まえ うえ した なか さき ため はず わけ ほう ところ つもり
かい かな かも なの なら のに ので まで から より だけ ほど しか さえ でも とも もし まず また すぐ ずっと もっと とても かなり やっと きっと たぶん いつ いつも いくら いくつ どれ それ これ あれ この その あの ある いる する
なる くる いく みる いい よい ない ほら ねえ さあ やあ あら まさか さて では じゃあ うち そと よる ひる あさ   おく とう にい かつ もと いち にん さん ちゃん くん さま です ます した して ような ように ようだ
との かの あんな そんな こんな どんな はるか""".split())
# Of these, nothing is said that is not also said of a name. The others are asked for, sent, late and expensive like
# everything else: この件も一緒に, 県に電話して, 秋に連絡します. There it takes a clearer sign that somebody is meant.
_NAMELIKE=set("""愛 藍 哀 青葉 麻 泉 霞 可憐 桐 琴 小鳥 木の葉 幸 雫 静か 鈴 椿 翼 蕾 凪 渚 葉月 春日 瞳 日向 響き 姫 日和 蛍 魔王 誠 岬 水木 大和 結い 優 百合 洋 吉野 蘭
陸 律 龍 竜 若葉 若菜 巧み 匠 大志 大地 大河 悟る 歩む 進む 光る 香る 薫る 望む 実る 稔る 守る 護る 巡る 忍ぶ 昇る 登る 渡る 通る 青い 明 燃え 萌え 心 直 東 南 北 西 連 輪""".split())
# Nobody talks to them: 空に電話して is somebody.
_SILENT=set("""海 空 光 星 月 風 雨 雲 波 森 林 山 川 桜 梅 桃 菊 虹 夢 霧 雷 太陽 朝日 夕日 紅葉 苺 柚子 島 池 丘 浜 滝 谷 石 橋 緑 港 影 先 明かり 灯り 生み 産み 春 夏 秋 冬 五月 花 雪
砂糖 塩 貝 襟 眉 繭 鼻 皿 宝 竹 松 絵馬 笑み 勇気 有機 意図 糸 未来 地下 台地 麦 風化 希望 望み 恵み 祈り 息吹 絆 歩み 香り 薫り 実り 奏で 叶え 彼方 理科 和歌 花火 弦 剣 巻 薪 縞 堀 斧 蜜 初め 始め 咲き 封 塀 沢 潮""".split())
# These are asked and called every day, and no name is meant: 母に聞いて, 店に頼む
_BODIES=set("店 親 母 父 兄 姉 弟 妹 客 敵 神 皆 誰 妻 夫 娘 息子 孫 僕 私 俺 君".split())
# One kanji that is an everyday word of its own. What was registered so is written where somebody is meant.
_ONE={word for word in COMMON if len(word)==1}|set("気神犬猫国米額学楽型景王城寺門鍵鏡旅船曲詩劇節句円玉球砂岩泥灰炎煙湯氷嵐泡芽草苗種枝幹根杉梨栗柿豆芋麦蝶蜂亀鶴熊鹿羊馬牛豚虎鼠肉魚茶酒薬熱血骨歯首腕指肩腰窓壁机箱袋傘靴服客恋嘘"
    "罪罰癖暇列市区村毒腸胃肺肝脳皮毛羽尾角牙敵味点線面図表差和積比倍秒分年朝晩左右段組班課部号番野原里丁都府党派軍隊将棋銭銀銅鋼油炭糖酢彩雛鳥虫花葉実種穴傷汗涙息命運縁恩愛情夢税金札帯紐布綿絹針糸笛鐘太鼓弓矢刀盾旗印判券札証値単位昼央行室民閥碁")
# Said behind it, a verb tells more of the thing: 巡る季節, ひかるボタン
_COUNTED=re.compile("[一二三四五六七八九十百千万何数]+(?:[本人個枚回年月日時分秒円度台匹冊歳階番件点名社校]|番目)")
_VERBS=set("めぐる あゆむ ひかる のぞむ まもる みのる かおる すすむ わたる のぼる しのぶ さとる とおる かける しげる まさる みつる".split())
# Kanji that names are made of. A word of these that is no everyday word is somebody's name.
_NAMING=set("愛葵茜秋明晶彰章朝麻梓亜安杏伊衣依唯維市一五郁樹斎斉齋齊藤莉里理梨李璃利律凛凜琳鈴玲麗怜礼令伶蓮恋廉涼諒遼良亮陽菜奈那七南凪渚夏海美未実心優結由佑悠祐裕侑友勇雄有柚夕花香華佳加嘉可歌果日妃緋姫比飛桃萌百望茉真眞舞摩万磨沙紗咲桜櫻早紀希季貴輝樹葉"
    "羽音琴古都詩史志織栞栄永瑛英恵絵江枝千智知朋巴遥遙春陽晴治晋慎新信伸誠聖征清成星晟世瀬節雪幸光広宏浩弘洋寛博紘裕尋大太多汰拓卓匠巧琢哲徹達也哉弥彌矢八耶野乃之埜子湖瑚胡仁人士司嗣次二史吾悟梧護剛豪郷強毅武健賢謙憲研兼建圭恵慶敬啓慧桂恭京"
    "響杏叶奏湊颯蒼碧翠翔昇祥将正匡政雅昌允誉孝隆貴高崇岳学岬充満光瑠琉留流龍竜辰虎寅寧音々穂保歩帆芳郎朗浪露芽芙冬風楓蕗文郁馬真麻槙牧円丸稀綺輝槻月都津鶴敦篤淳純潤順準隼駿俊舜瞬旬直尚復朔作索駆渡渉航晃煌滉昂昴皓幹基元素源弦玄絃彩綾絢文礼采"
    "渡辺邊邉部高髙橋崎﨑沢澤浜濱濵廣島嶋嶌桜井川田山村本松林森木小原上中下池石岡尾内坂阪谷塚戸平水宮和倉黒白金杉竹梅")
# These are said like a name, and mean something else much more often.
_NO_NAME=set("""一緒 由緒 介護 介助 一環 透明 永久 宇宙 大陸 真珠 倫理 黎明 暖冬 久々 虹彩 若年 佐渡 公平 高貴 幸福 平和 花見 花梨 真夏 真冬 真昼 小春 千秋 千歳 奈良 千葉 早苗 由来 音色 立夏 真理 正直 正義 正月 和歌 音楽 日光 月光 日月 大樹 樹里 空海 明治 大正 昭和 平成 令和 英明 賢明 文明 公明 光明 聡明 優秀 優美 優雅 雅楽 美化 文化 開花 英語 英雄 皇子
玉子 女子 男子 利子 梅子 菓子 帽子 調子 様子 亜鉛 東京 京都 有利 有名 有望 志望 真実 誠実 実花 結実 果実 充実 友人 友好 美容 美味 華美 栄華 光栄 陽光 陽気 元気 輝度 水星 金星 星空 青空 福音 母音 子音 和音 雪月 花月 風花 風音 武士 忠誠 仁義 理由 自由 知人 知恵 恩恵
和紙 真紅 紅茶 弥生 卯月 皐月 文月 霜月 如月 七夕 永遠 美空 初音 心音 天使 弓道 一位 一次 一時 一度 一日 一部 二部 三日 四日 五日 一人 二人 大人 大小 大金 大雪 大和 大将 中心 中古 上手 上部 下部 上下 下水 上水 小雪 小学 大学 中学 高音 低音
高原 高山 高木 小川 小山 大山 大川 松林 竹林 森林 山林 山里 里山 山村 山海 海山 山川 川上 川下 川村 村里 田村 田中 山中 山本 水田 水車 水平 水上 水中 水戸 金山 銀山 石川 石山 池田 和田 和泉 白金 黒川 黒田 青木 赤木 原田 上田 下田 中田 中村 中山 中野 広島 福島 徳島
長崎 宮崎 川崎 高崎 浜松 高松 高知 富山 岡山 松山 松本 小倉 大島 小島 宮城 山形 香川 石垣 直前 直後 直実 美人 友里 新星 新春 新月 新一 新人 世紀 世良 成人 成実 成立 清純 純真 純金 純白 達成 達人 将来 作成 作文 作家 本文 本名 本人 本位 本日 今日 明日 明朝 早朝 朝日
夕日 夕凪 夕月 秋風 春風 春日 春夏 秋冬 夏冬 冬夏 季節 時雨 花火 花粉 花輪 火花 桜花 桜桃 桃花 百花 百人 百合 千人 万人 万里 千里 千両 金利 利益 有理 無理 料理 管理 整理 道理 物理 心理 真心 良心 初心 本心 安心 安全 安産 安美 健全 健美 健康 保健 保育 保全 保有 所有 共有 特有
哲学 文学 理学 学理 歌手 歌人 詩人 詩歌 俳人 武道 武器 強風 強化 強力 協力 信仰 信号 信二 通信 音信 光信 交信 威信 自信 確信 発信 清水寺 日和 和平 和解 和風 洋風 西洋 海洋 太平洋 大洋 東洋 遠洋 航海 渡航 直航 運航
結果 友達 内部 円安 円高 文章 一瞬 唯一 朔日 沢山 絵本 上司 野菜 白黒 政治 平日 野原 二日 恋愛 多彩 基本 上昇 日中 古都 保護 復元 高次 直木 三国 信義 文武 明朗 清明 花林 美麗 光彩 水彩 彩色
日本 一月 二月 七月 八月 大阪 秋田 山梨 愛知 和歌山 雪山 海水 海里 湖水 川辺 水辺 月日 広大 新作 流星 和文 礼金 晴朗 夏日 樹木 果樹 杏仁 小金 太平 明白 明星 文人 成果 音響 光学 日直 一本 二本 一歩 一流 大木 大海 上京 上達 上流 中流 中部 下山 下流 本音 本部 本流 本島
山岳 水流 水源 水素 木馬 木星 木々 平野 白衣 黒人 直流 志士 哲人 史実 史上 学部 学士 千円 百円""".split())
# One of these alone is a name as well: 倫 for 鈴. Of the others, 蓮 and 楓 are plants, 稀 is seldom.
_NAME_ALONE=set("倫臨琳綸凛凜綾絢亮諒遼涼稜玲伶怜澪漣廉昴翔颯奏湊叶圭慶啓慧慎晋仁尋純淳潤舜駿俊隼瞬聡智哲徹拓琢健賢謙憲征昌晶彰祥匡恭亨孝浩航晃煌昂皓洸滉紘郁旭彬惇敦篤寧渉亘琉瑠莉茉薫")
# One sign in two shapes.
# How the kanji of names are said in them, the usual way first. Windows knows few names, and tells how the single kanji are said.
_IN_NAMES={x[0]:x[1:].split(",") for x in """愛あい,な,ま,めぐ,あ 葵あおい,き 茜あかね 秋あき,しゅう 明あか,あき,あ,めい,はる 晶あき,あきら,しょう 彰あき,あきら,しょう 章あき,しょう,あきら 朝あさ,とも 麻ま,あさ 梓あずさ 亜あ 安やす,あん,あ 杏あん,きょう,あんず 伊い 衣い,え 依い,え,より
  唯ゆい,ゆ,い,ただ 維い,ゆき 市いち 一かず,いち,い,はじめ,ひと 五ご,い,いつ 郁いく,かおる,あや,ふみ 樹き,いつき,たつき,じゅ 斎さい,いつき 斉さい,なり,ひとし 齋さい 齊さい 藤ふじ,とう 莉り 里り,さと,さ 理り,まさ,みち 梨り,なし 李り,もも 七なな,な,しち
  万ま,まん,かず 上うえ,かみ 下した,しも 世よ,せ 中なか 丸まる 乃の 之ゆき,の 也や,なり 二じ,に,ふた 井い 京きょう,けい,みやこ 亮りょう,あき,すけ 人と,ひと,じん 仁に,じん,ひと,ひとし 令れい,り 伶れい,り 伸しん,のぶ 佑ゆう,すけ,ゆ 作さく 佳か,よし,けい
  侑ゆう,ゆ 俊とし,しゅん 保やす,たもつ,ほ 信のぶ,しん,あき 倉くら 健けん,たけ,たける 優ゆう,ゆ,まさ 允まさ,みつ 元げん,もと 充みつ,みつる 光みつ,こう,ひかり,ひかる,ひか,あき 八や,はち 兼かね,けん 内うち 円まど,まどか,えん 冬ふゆ,とう 凛りん,り 凜りん,り
  凪なぎ,な 利とし,り 剛つよし,たけ,ごう 加か 勇ゆう,いさ,いさむ 匠たくみ,しょう 匡まさ,ただし,きょう 千ち,せん,ゆき 卓たく,たか,すぐる 南みなみ,なみ,な 博ひろ,はく,ひろし 原はら 友ゆう,とも,ゆ 古こ,ふる 可か 史し,ふみ 叶かな,かのう,かなえ,と 司つかさ,し,じ
  吾ご,あ 和わ,かず,なご,より,かつ 咲さ,さき,え 哉や,か,かな 哲てつ,さとし,あき 啓けい,ひろ,あき 嗣し,つぐ 嘉よし,か 圭けい,か,よし 坂さか 埜の,や 基もと,き,もとい 塚つか 士し,じ,と 夏なつ,か 夕ゆう,ゆ 多た 大だい,ひろ,はる,た,まさ 太た,たい,ふとし 奈な
  奏かな,そう,かなで 妃ひ,き 姫ひめ,き,ひ 子こ,ね 孝たか,こう,たかし 季き,とし 学まなぶ,がく 宏ひろ,こう,ひろし 実み,みの,みのる,さね,みのり 宮みや 寅とら 寛ひろ,かん,ひろし 寧ね,ねい,やす,しず 将まさ,しょう 尋ひろ,じん 小こ,さ,お 尚なお,しょう,ひさ,たか
  尾お 山やま 岡おか 岬みさき 岳たけ,がく,たか 島しま 崇たか,しゅう,たかし 崎さき,ざき 嶋しま 嶌しま 川かわ,がわ 巧たくみ,こう 巴ともえ,は,とも 帆ほ 希き,のぞみ,ま,け 平へい,ひら,たいら 幸ゆき,さち,こう,さ 幹みき,かん,もと 広ひろ,こう 廉れん 廣ひろ
  建たけ,けん,たつ 弘ひろ,こう,ひろし 弥や,み,ひさ 弦げん,つる,いと 強つよ,きょう,つよし 彌や 彩あや,さ,いろ,さい,あ 征せい,ゆき,まさ 律りつ,のり,り 復また 徹てつ,とおる 心ここ,こころ,み,しん,こ 志し,ゆき 怜れい,れ,りょう,さと 恋れん,こい,こ,れ
  緒お,しょ 恭きょう,やす,たか 恵え,めぐみ,めぐ,けい,よし 悟ご,さとる,さと 悠ゆう,はる,ひさ,ゆ 慎しん,まこと,のり 慧けい,え,さと,あき 慶けい,よし,のり 憲けん,のり 成なる,なり,せい,しげ 戸と 拓たく,ひろ 摩ま 政まさ,せい 敦あつ 敬けい,たか,のり 文ふみ,あや,ぶん,ふ,み
  新しん,あらた 日ひ,か,にち,はる 早さ,はや 旬しゅん 昂こう,たか 昇しょう,のぼる,のり 昌まさ,あき,しょう 星せい,ほし,ら,せ 春はる,しゅん,は 昴すばる,こう 晃あき,こう,ひろ,てる 晋しん,すすむ 晟せい,あき 晴はる,せい,は 智とも,ち,さと,さとし 月つき,る,づき,つ
  有ゆう,ゆ,あり 朋とも,ほう 朔さく,はじめ 朗ろう,お,あき 望み,のぞみ,のぞむ,も 木き,こ,もく,ぎ 未み 本もと,ほん 杉すぎ 村むら 松まつ,しょう 林はやし,りん,ばやし 果か 枝え,えだ 柚ゆ,ゆず 栄えい,さかえ,ひで,よし 栞しおり,かん,か 桂けい,かつら,か
  桃もも,も,とう 桜さくら,さ,おう 梅うめ,めい 梧ご 森もり 楓かえで,ふう,か 槙まき 槻つき,き 橋はし 櫻さくら 次じ,つぐ,つぎ 歌か,うた 正まさ,ただし,しょう 武たけ,む,たけし 歩あゆ,ほ,ふ,あゆむ,あゆみ 毅たけ,つよし,き 比ひ 水み,みず,すい 永なが,えい,はる,ひさ
  江え 池いけ 汰た 沙さ 沢さわ,ざわ 治はる,じ,おさむ 洋よう,ひろ,ひろし 津つ,づ 流る,りゅう 浜はま 浩ひろ,こう,ひろし 浪なみ,ろう 海み,うみ,かい,あま,な 涼りょう,すず 淳じゅん,あつ 清きよ,せい,きよし 渉わたる,しょう 渚なぎさ,な,さ 渡わたる,と
  湊みなと,そう,かな 湖こ 満みつ,まん,みつる 源げん,もと 準じゅん 滉こう,ひろ,あき 潤じゅん,ひろ 澤さわ,ざわ 濱はま 濵はま 瀬せ 煌こう,きら,あき 牧まき 玄げん,はる,ひろ 玲れい,れ,あき 琉る,りゅう 琢たく 琳りん 琴こと,きん 瑚こ,ご 瑛えい,あき,え 瑠る,りゅう
  璃り 田た,だ 由ゆ,よし,ゆう 留る,りゅう,とめ 白しろ,はく,ましろ 百もも,も,ゆ 皓こう,ひろ,あき 直なお,ただ 眞ま,まさ,しん 真ま,まさ,まこと,しん,み 瞬しゅん 矢や 知ち,とも 石いし 研けん 碧あおい,あお,みどり,たま 磨ま 礼れい,あや,のり,れ 祐ゆう,すけ,ゆ,ひろ
  祥しょう,よし,さち 稀き,まれ 穂ほ,お 竜りゅう,たつ 竹たけ 節せつ,よ 篤あつ,とく 紀き,のり,とし 純じゅん,すみ,ずみ 紗さ,しゃ,すず 紘ひろ,こう 素もと,す 索さく 絃いと,げん 結ゆ,ゆい,ゆう 絢あや,けん 絵え 綺あや,き 綾あや,りょう 緋ひ 織おり,お 美み,よし,はる
  羽は,わ,はね,う,ば 翔と,しょう,かける,か,は 翠みどり,すい,あきら 耶や 聖せい,まさ,きよ,ひじり,しょう 胡こ 舜しゅん 舞まい,ま 航こう,わたる 良りょう,よし,ら 芙ふ 花か,はな,は 芳よし,ほう 芽め,が,い 英えい,ひで,え 茉ま 菜な,さい 華か,はな,はる
  萌もえ,も,めぐ 葉は,よう,ば 蒼そう,あお,あおい 蓮れん,は 蕗ふき 虎とら,こ,たけ 裕ゆう,ひろ,ゆ,やす 詩し,うた 誉ほまれ,たか,よ 誠せい,まこと,まさ 諒りょう,まこと 謙けん 護まもる,ご 谷たに,や 豪ごう,たけ 貴たか,き,たかし 賢けん,さと,まさ
  輝き,てる,あきら,ひかる 辰たつ 辺べ,なべ 達たつ,さと 遙はる,はるか,よう 遥はる,はるか,よう 遼りょう,はる 邉べ,なべ 邊べ,なべ 那な 郎ろう,お 部べ 郷ごう,さと 都と,みやこ,つ 采あや,こと,さい 野の 金かね,きん 鈴すず,れい,りん 阪さか 陽ひ,はる,よう,あき
  隆たか,りゅう,たかし 隼はや,しゅん,じゅん,はやと 雄ゆう,お,たけ,かつ 雅まさ,みやび,か 雪ゆき,せつ 露ろ,つゆ 音ね,おと,おん,と,お 響ひびき,きょう,ひび 順じゅん,よし,のぶ 風ふう,かぜ,か,ふ 颯そう,はや,はやて,さつ 飛ひ,と,たか 香か,かおり,かおる,かお,きょう
  馬ま,うま,ば 駆く,かける 駿しゅん,とし,はや 高たか,こう 髙たか 鶴つる,ず 麗れい,うらら,れ,り 黒くろ 龍りゅう,たつ 﨑さき,ざき 空そら,く,あ,たか 立りつ,たつ,たち,た 雛ひな 芹せり 朱あか,しゅ,す,あけ 祢ね 禰ね 久ひさ,く 遠とお,おん,と 紅くれ,べに,こう,あか
  向た,むかい,ひゅう 介すけ 輔すけ 助すけ 祈いのり,き 彦ひこ 斗と 翼つばさ 透とおる,とう 柊しゅう,ひいらぎ,ひ,しゅ 凌りょう 旭あさひ,あき 陸りく,む,むつ 椿つばき 菫すみれ 紬つむぎ 雫しずく 澪みお,れい,み 蘭らん 苺いちご,まい 桔き 梗きょう 鳴なる,めい 来らい,く,き
  丞じょう,すけ 佐さ 綸りん 倫りん,みち,とも,のり 臨りん 燐りん 鞠まり 毬まり 灯あかり,とう,ひ 耀よう,あき 曜よう 要かなめ,よう 橘たちばな 稲いね,いな 苗なえ 霞かすみ 霧きり 雨あめ,う 虹にじ,こ,な 暖はる,のん 温はる,おん,あつ 陵りょう 凉りょう,すず 昊そら,こう
  天あま,そら,てん,たか 宙そら,ひろ 宇う 銀ぎん 珠たま,じゅ,み,す 珀はく 琥こ 瑶よう 瑞みず,ずい,たま 玖く 伽か,とぎ 羅ら 楽らく,ら 嶺れい,みね,ね 零れい,れ 黎れい 煉れん 漣れん 連れん 若わか 環たまき,かん 稚わか,ち 椛もみじ,か 禾か 三み,さん,ぞう 四し,よ
  六む,ろく 九く,きゅう 十と,じゅう 汐しお,せき 波なみ,は 湧ゆう,わく 雲くも,も 鷹たか,よう 鳳ほう 鴻こう 隣りん 輪りん,わ 青あお,せい,はる 赤あか 緑みどり,ろく 紫し,むらさき,ゆかり 色いろ 桐きり,ひさ 楠くす,な 柳やなぎ 栗くり 菊きく 萩はぎ 芦あし 芝しば 荒あら
  葛くず,かつ 蔵くら,ぞう 造ぞう 蛍ほたる,けい 蝶ちょう 道みち,どう 進すすむ,しん 通みち,とおる 勝まさる,かつ,しょう 勢せい 弓ゆみ 忍しのぶ 恩おん 想そう 慈じ,ちか 我が 滝たき 岩いわ 河かわ 浦うら 港みなと 船ふな,ふね 園その 城しろ,き,じょう 堂どう 門かど,もん
  関せき 前まえ 西にし 東あずま,ひがし,はる 北きた 口くち,ぐち 根ね 宗むね,そう 富とみ,と 岸きし 神かみ,こう,しん 福ふく 筒つつ 細ほそ 角かど,すみ 近ちか,こん 長なが,おさ 増ます 飯いい 熊くま 猪い 犬いぬ 鳥とり 鹿しか,か 魚うお 貝かい""".split()}
# Common names that Windows and the list above tell in another way first.
_NAMED_SO={name:said for said,*names in map(str.split,"""れん 蓮 廉|もえ 萌|ゆう 侑|ゆい 唯 結 優衣 結唯 優結 柚衣|けい 慧|しゅう 柊|さく 朔|こう 煌|とおる 透|まどか 円|まこと 真|あおい 碧 蒼 葵衣|みのり 実|さき 咲|ひとし 斉
はる 晴|あん 杏|いつき 樹|あらた 新|うた 詩|じん 仁|しゅん 隼|まなぶ 学|かなめ 要|るい 類|あゆむ 歩 歩夢|あかり 灯 朱里 朱莉 明莉|みやび 雅|かおり 香|しずか 静|たまき 環|げん 弦|れい 零|かなえ 叶|はやて 颯
ゆうと 悠人 悠斗 悠翔 勇人 勇斗 勇翔|ゆいと 結翔 結斗 結人 唯人|そうた 奏太 湊太 聡太 颯汰 蒼汰|りひと 理人|しょうへい 翔平|しょうた 将太|だいき 大輝 大貴 大希|だいち 大智|けんと 健人 賢人 健斗|たいが 泰雅|こうじ 康二|こうき 光輝 幸輝
ゆうだい 悠大|ゆうま 優真|ゆうき 裕貴 祐貴 結希|かずき 和輝 一輝|たかひろ 貴大|れんと 蓮斗 蓮人|まさき 真樹|とうま 柊真|いぶき 一颯|れいじ 怜司|りょうじ 涼司|みつき 光稀|そうま 奏真 湊真|はると 遥翔 悠陽斗
ゆいな 結菜 結奈|ゆいか 結花 結香|ゆあ 結愛 悠亜 優愛 由愛|ひまり 陽葵|みゆ 心結 美優 心優|ここあ 心愛|ここね 心音|かのん 花音 奏音 歌音|いろは 彩葉|ゆずは 柚葉|ゆずな 柚奈|みう 美羽|ななみ 七海|なな 菜々 奈々|ねね 寧々
あやか 彩花 彩夏 彩華|もえか 萌香 萌花|ももか 桃花 百花 百香 萌々香|そら 蒼空|れいな 麗奈 玲那|あいり 愛梨 愛莉|あかね 朱音|きょうこ 杏子|おとは 音羽|かほ 夏帆|なつみ 菜摘|さくら 桜良|かんな 環奈|すずか 涼香|せな 星奈|せいら 聖良
ひかり 光里|ふうか 風花|まゆ 真優 茉優 麻友|まや 麻弥|みあ 美愛|りんね 凛音 凜音|りょうこ 良子|ゆうな 優菜 夕菜|みく 美空 美玖 未久|かいり 海里|しおん 詩音|りおん 莉音 理音|かな 花菜 花奈|ゆいあ 唯愛""".replace("\n","|").split("|")) for name in names}
@functools.lru_cache(400)
def name_readings(word):
    """The ways to say a name by its kanji, in hiragana. Empty when one of them is not in the list."""
    ways=[("","")];before=""
    for sign in re.findall("[一-龯々﨑髙]|[^一-龯々﨑髙]+",word):
        sign=before=before if sign=="々" else sign
        each=_IN_NAMES.get(sign,()) if _KANJI.match(sign) or sign in "﨑髙" else (hiragana(sign),)
        # 湊|斗 is みなと, 灯|里 is あかり: the second sign only repeats the last letter.
        ways=[(way,last) if len(last)>2 and len(said)==1 and last[-1]==said else (way+said,said) for way,last in ways for said in each][:300]
    return tuple(dict.fromkeys(([_NAMED_SO[word]] if word in _NAMED_SO else [])+[way for way,_ in ways]))

@functools.lru_cache(2000)
def _off_by_name(said,word):
    return min((distance(said,sound(flat(way)[0])) for way in name_readings(word)),default=99)

_SHAPES={c:group[0] for group in "凜凛 高髙 崎﨑嵜 浜濱濵 辺邊邉 斎齋斉齊 沢澤 桜櫻 恵惠 真眞 広廣 遥遙 島嶋嶌 富冨 国國 瀬瀨 徳德 栄榮 寿壽 竜龍 弥彌 円圓 実實 静靜 来來 礼禮 晃晄 郎郞 館舘 桑桒 峰峯 吉𠮷 条條 滝瀧 篠筱 万萬 与與 亜亞 尭堯 槙槇 祐祐 薫薰 隆隆 黒黑 紘絋".split() for c in group}
def one_shape(word):
    return "".join(_SHAPES.get(c,c) for c in word)

# Everyday words in katakana make other words with what follows: クラウドサービス, アップルパイ, カーソルキー
_THINGS=set(map(lambda word:flat(word)[0],"""アイスクリーム アウトドア アカウント アクセス アクション アップル アプリ アメリカ アルバム アルファ イエロー イベント イングリッシュ インターネット ウィンドウ ウィンター ウェディング エアコン エネルギー エンジン
オリジナル オレンジ オンライン カーソル カーテン カスタム カメラマン カレンダー ガーデン ガソリン キッチン キャッシュ キャラメル キャンプ クイーン クッキー クラウド クロック クロール クラッシュ クラシック クリーム クリーン クリスタル クリスマス クリップ グラウンド グリーン グループ
グローバル ケーブル コーヒー コスモス コンビニ コンピューター ゴールデン ゴールド サーバー サービス サイクル サッカー サマー サンデー サンプル システム シルバー ジュース スーパー スタート スタンド ステージ ストア ストリート スピード スプリング スペース スポーツ スマート
セキュリティ センター ソフトウェア タイトル タクシー ダイヤモンド ダウンロード チェック チェリー チョコレート テーブル テクノロジー テレビ ディスク デザイン デジタル データ トラック トロピカル ドクター ドライブ ドラゴン ドリーム ナチュラル ニュース ネットワーク
ノーマル ハードウェア ハッピー ハロウィン バースデー バイオレット バスケット バッテリー パーソナル パープル パスワード パソコン パラダイス パワー ビジネス ビタミン ファイル ファッション フォルダー フライト フラワー フリー ブラック ブロック ブラウン ブランド ブルー プライベート プレミアム
プログラム プロジェクト ホームページ ホワイト ボトル ポイント マーケット マスター マルチ マンゴー ミュージック ミルクティー ムーン メープル メッセージ メディア メモリー モーニング モバイル ユニバーサル ライオン ライフ ラッキー ラベンダー リサイクル リンク レインボー レコード レモン
ローカル ロイヤル ロイズ ロケット ロボット ワイヤレス ワンダー
コミック コメディ ブランコ ランチ マージン ページ マーチ プール レポート ロッカー キット セット ヒット スラックス ローション モーション リアクション スイッチ クローズ ハーフ ハーブ ハート ケース コース ベース ソース バイク マイク ネット オープン コンパス
ルーム チーム スノー モデル バンド ホテル バッグ ベッド ボール メール ルール レベル サイズ サイト サイン シート シーン スーツ スープ センス タイプ タイム チーズ チャンス テスト テーマ トップ ドレス ドラマ ノート パーティー パターン ビデオ フィギュア プラス プラン ペース ボタン
マナー ミルク メニュー メンバー ユーザー ライト ラスト リスト レース レモン ワイン コピー コード カード カバー カメラ カラー ガイド ギター クラス グラス ゲーム コスト コップ サラダ シャツ ショック ストック スタッフ スマホ タオル ダンス テント ドア ナイフ ニーズ バランス パンダ""".split()))
# These go with a name as well.
_SUITS=re.compile("サン|チャン(?!ネル|ス|ピオン|ト)|クン|サマ(?!ー)|コード|デスクトップ|チャット|オーパス|ソネット|ハイク")
# Somebody is meant.
_PERSON=re.compile(
    r"さん|ちゃん(?!と)|くん|さま|君|様|殿|先輩|先生|氏|ったら|ってば|たち|達|本人|自身|"
    r"(?:に|には|にも|にだけ|へ)(?:聞|きい|頼|たの|お願|おねが|伝|つた|言|教|任|渡|送|連絡|相談|話|確認|共有|指示|依頼|メール|返事|見せ|やら|お礼|電話)|"
    r"(?:が|も|は|って)(?:言|いっ|話|書|作|教|送|調べ|見つけ|やっ|決め|担当|笑|怒|どう思|なんて|何て|何と|知って|くれ)|"
    r"と(?:話|相談|一緒|打ち合わせ)|から(?:返|連|メール|電話|聞|届)|の(?:声|返事|案|意見|担当|せい|おかげ|やつ|誕生日)")
# The name is said like an everyday word, 陸 or 先 or 青い. These tell that the name is meant.
_TITLE=r"さん|ちゃん(?!と(?!一緒|いっしょ|遊|話|会|行|いっ|いく|仲|付き合|[がはものね、]))|くん|さま|君|様|殿|氏|先輩|先生|ったら|ってば|たち|達|本人|自身"
_TO=r"(?:に|には|にも|にだけ|へ)(?!水|つれ|連れて|行|来(?![週月年])|い[っくき]|き[たてま]|戻|帰|出か|走|並|通|分け)"
_ASK="聞い|聞く|聞け|(?<!依)頼(?![りるれっ])|お願い|伝え|言っと|言って|教えて|任せ|見せ|やらせ|やっても|手伝|内緒|お礼"
_TASK=_ASK+"|渡し|渡す|送っ|送る|投げ|振っ|回し|連絡|相談|話し|確認|共有|指示|依頼|メール|返事|返信|電話|預け|報告|声を"
_DONE="(?:出し|作っ|つけ|まとめ|やっ|書い|送っ|教え|見つけ|見|直し|調べ|手伝っ|持っ|来|買っ|探し|選ん|読ん|入れ|返し|して|し)て(?:くれ|もら|ほし|欲し)"
_THEIRS="(?:返事|回答|案|意見|担当|誕生日|散歩|ご飯|ごはん|餌|世話)"
_OWN="の"+_THEIRS
_CALLED=re.compile(_TITLE)
_ASKED=re.compile(_TITLE+"|"+_TO+r"(?:[^、。をがは]{0,3}[をはも]?)(?:"+_ASK+r")|が(?:言っ|話し|笑っ|怒っ|教えて|寝て|起きて|泣いて|食べて|歌って)|は(?:寝て|起きて|怒って|泣いて|笑って)")
_GIVEN=re.compile(_TO+r"(?:[^、。をがは]{0,6}[をはも]?)(?:"+_TASK+")")
_TALKS=re.compile(_TO+r"(?:[^、。をがは]{0,6}[をはも]?)(?:"+_TASK+r")|から(?:返[事信]|連絡|メール|電話)|"+_OWN+r"|を(?:誘|起こし)|なら(?:直せ|でき|分か|わか|知って|やって)|"
    r"と(?:話し|相談|打ち合わせ|長?電話|会[いうっ]|けんか|喧嘩|仲|付き合|待ち合わせ|手分け|分担)|(?:が|は|も)(?:担当|どう思)|(?:宛て?|当て|あて)の(?:荷物|手紙|メール|電話|伝言)|の?[2-9２-９二三四五六七八九]人")
# 雪が窓を叩いている, 光が部屋を照らしている
_ALIVE=re.compile(_TALKS.pattern+r"|(?:が|は|も)[^。、]{0,10}(?:走り回|駆け回|はしゃ|暴れ|甘え)|と[^、。は]{1,6}(?:は|が)仲|(?:は|が)仲が?(?:い|良|悪)|"+_TO+"[^、。]{0,8}てあげ"+r"|が[^、。]{0,8}?"+_DONE+r"|(?:が|は|も)(?:ね|さ)?、?[^。、]{0,10}(?:寝て|起きて|言って|話して|怒って|泣いて|笑って)|と一緒に|で(?:手分け|分担)|を呼び出|"
    r"が[^、。がは0-9０-９]{1,8}を(?!超|越|占|示|含|上回|下回|叩|照ら|包|覆|揺ら|押|打|飾|染|洗|濡ら|削|運|呼|埋め|隠|遮|塞|誘|連れ|見せ|変え)[^、。]{1,8}て(?:い?る|い?た)")
_WORKS="(?:調べ|作っ|作ら|確認し|見て|見せ|読ん|読ま|翻訳し|訳し|考え|探し|選ん|説明し|手伝|決め|直し|直さ|やっ|やら|答え|チェックし|レビューし|修正し|対応し|進め|片付け|整理し|計算し|テストし|実装し|まとめ|検証し|分析し|設計し|試し|監視し|管理し|評価し|判断し|比較し|編集し|(?:文章?|資料|コード|記事|メール|返信|案|手紙|レポート|報告書?|説明|原稿|台本|プログラム|要約|感想)を書[いか])"
_NAMED=re.compile(
    _TALKS.pattern+"|"+_TO+"[^、。]{0,12}?"+_WORKS+r"[^、。]{0,3}?(?:て?(?:もら|いただ|ほし|欲し)|せて|せる|せた|せよう|せとい)|(?:が|は|も)(?:言っ|話し|書い|作っ|教え|送っ|調べ|見つけ|笑っ|怒っ)|(?:が|は|も|さえ)[^、。]{0,8}?"+_DONE+r"|も(?:来る|一緒)|"
    r"が[^、。がは0-9０-９]{1,8}を(?!超|越|占|示|含|上回|下回)[^、。]{1,8}(?:て(?:い?る|い?た)|た(?:$|[。！？!?]))|(?:が|は|も)(?:ね|さ)?、?[^。、]{0,10}(?:寝て|起きて|言って|話して|怒って|泣いて|笑って|食べて|飲んで|読んで)|"
    r"の(?:だ(?:$|[。、よねけか])|です)|と一緒に|(?:が|は|も)[^、。]{0,12}が(?:苦手|好き|嫌い|得意)|と遊[びんぶ]|で(?:手分け|分担)|を(?:呼|連れ|迎え)|"
    r"と[^、。は]{1,6}(?:は|が)仲|(?:は|が)仲が?(?:い|良|悪)|"+_TO+"[^、。]{0,8}てあげ"+r"|の(?:車に|家に|家で|部屋に|隣に|仕事だ|作った|書いた|言った|言う)|(?:じゃなく|ではなく)[^。]{0,8}担当")
# 青い, 進む: nothing of this follows a word that ends so.
_NO_WORD=re.compile("だ(?!け|ろ|か|が)|を|へ|って(?:誰|だれ)|が来[たてる]|、(?:お願い|聞いて|教えて|見て)|は(?!ず)|も(?!の|っと|う)|が[い良]い|に(?!違|ちが|は|も|つれ|連れ|越し|こし|決ま|きま|従|したが|あた|当た|至|いた|つい|耐|堪|足|すぎ|過ぎ|せよ|しろ|して|し[たろ])|"+_OWN)
_FORMS=re.compile("[一-龯々]+[うくぐすつぬぶむる]|[青蒼碧赤紅白黒荒粗早速高安長短多少深浅広狭強弱重軽暗熱暑寒遠近太細硬固堅甘辛苦渋若古]い|[一-龯々]+(?:[しきるたさなか]|らか)い|結い")
_THIS=re.compile("(?:[このそど]の|あの|例の|今回の|先日の|前回の|今度の|次の|別の|同じ|各|全|毎|何)$")
# The same for かい, ゆう, なお, そう: at the beginning, or behind a particle.
_KANA_NAMED=re.compile(_TO+r"(?:[^、。をがは]{0,6}[をはも]?)(?:"+_TASK+r")|は(?:もう|まだ|どこ|元気|帰|来|寝|起|休)|も(?:呼|来|帰|一緒)|と(?:行[くっき]|帰|話|一緒|会[いうっ]|遊)|が(?!い[いき]|良|あ|な)|を(?:呼|誘)|だけ(?:来|帰|呼)|どこ|って(?:誰|だれ)")
_WHEN=re.compile("[朝昼夜夕今先前後次時昔](?:に|には|にも)|(?:[春夏秋冬]|[一二三四五六七八九十]月)(?:には|にも|に(?!"+_ASK+")|の担当|を迎え)|花(?:の(?:世話|担当)|に(?:水|話し))")       # 先に聞いて, 秋に連絡します
# Words that are said like a name, and here they are only themselves.
_ONLY=re.compile("(?:はるか|[遥遙]か|[空海山雲時水]の|宇宙の|地平線の|水平線の)(?:彼方|かなた)|(?:他人の)?空(?:似|耳|模様|梅雨)|他人のそら(?:似|に)|[凛凜]と(?:し|張|咲|立)|"
                 "お[一-龯](?:様|さま)|[0-9０-９一二三四五六七八九十何数][日夜]?連(?:ちゃん|チャン|続|休|勝|敗|泊)|桃の節句|日向ぼっこ|ひなたぼっこ|砂糖ちゃんと|そらぞらし|空々し|空前|空振|空回|見よう見まね|春一番|秋刀魚|ノアの[方箱]|クロード・?モネ|"
                 "さよなら|しょうがな(?=[いくさかしす。、]|$)|しょうがね[えぇー]|しょうもな|しょうが(?=焼|湯|[をがはのも])|いまさら|ことさら|まっさら|(?<=[のたるいな])せい(?=で|だ|か|に(?![聞頼お伝言教任渡送連相話電])|も|じゃ|です|なの|な|と[もはか]|$|[。、！？!?])|"
                 "あいだ(?=[はをにの])|(?<=[このそたるいう])あいだ(?=[がもまで。、]|$|[一-龯])|けんか(?=[しすをはが]|に(?![聞頼お伝言教任渡送連相話電])|ば[っか]|中|腰|別れ|相手|っ早)|"
                 "はるか(?=[遠昔上下先前]|に(?![聞頼お伝言教任渡送連相話電もは])|なる)|いまだに|(?<=[ァ-ヺー一-龯])につき|のどかな(?![のんら])|のどかわ|てつだ(?=[いうえおっわ])|てつや(?=明け|し)|まどから|たまら(?=な|ん)|"
                 "かなわ(?=[なぬん])|そらそう|こんのやろう|かよって(?=[いたるき])|のんだ(?![よね])|のんで(?=[いるたきみ]|しま|$|。)|なつか(?=[れなせし])|ごうかな|れいの(?=ごとく|件|あれ|やつ|もの)|けんこう|けんさく|けんとう|じんじゃ|あおぞら|"
                 "さやかな(?![のんら])|まりも|にな(?=っ[てた]|[りるれ])|のせいと[もはか]|海千山千|山の幸|海の幸|星の数|雪だるま|花より団子|桜前線|音沙汰|光の速さ|[はが]な(?:い|く)なる")
_ONLY_WHOLE=set("けんこう けんさく けんとう じんじゃ あおぞら まりも さよなら".split())          # けん is not in them. But 健朔 is said so
_NO_CALL=re.compile("を?(?:す[るれ]|し[てたまよなろ]|でき|さ[れせ])|な(?![らのん])|診断|第一")       # けんさくする, けんこうな
_ROLE=re.compile("(?:担当|当番|幹事|リーダー|係|代表|責任者)(?:は|って|が)$|(?:座って|立って|待って|やって|作って|書いて|話して|担当して|歌って|踊って|走って|言って|くれて)(?:い?る|い?た)の(?:は|が)$|"
                 "(?:やった|作った|書いた|言った|くれた|撮った|決めた|見つけた)の(?:は|が)$|(?:来て(?:い?ない|い?る)|空いて(?:い?る)|起きて(?:い?る)|残って(?:い?る))の(?:は|って)?、?$|(?:頼む|任せる|聞く|相談する|お願いする)なら$")
_REQUEST=re.compile("、[^。！？!?]*[をは][^。！？!?]*(?:[てで]|[てで][ねよ]|ください|くれる|くれない|お願い|おいて|といて|かな)(?:$|[。！？!?])")
_ANSWERED=re.compile("[てでるたねよ]、$")
_GREETING="(?:おはよ|おやすみ|お疲れ|おつかれ|ありがと|お?帰り|おかえり|ただいま|こんにちは|こんばんは|はじめまして|久しぶり|ひさしぶり|おめでと|ごめん|お願い|おねがい|よろしく|元気[？?]|[起お]きて|聞いて|きいて|助けて|たすけて|来て[。！!]|きて[。！!])"
_GREETED=re.compile("(?:^|[。！？!?、 　])"+_GREETING+"[^。！？!?、]{0,5}[、。！!]$")
# Nobody begins to talk with these, if it is no name. And these everyday words are written in kanji: 暇, 元気
_NO_BEGINNING=set("さえ とも よね".split())
_IN_KANA=set("さえ とも よね ひま げんき つよ なお ゆう かい さと もと みる".split())
_INTERJECTIONS=set("はい うん いや あら ほら まあ さあ ねえ やあ ええ ああ よし もう じゃあ では さて でも まだ また まず いま なに なん どう どうも どうぞ いい もし いつも みな みんな そう こう ただいま もっと すぐ ずっと".split())
def _either(words):
    return "(?:"+"|".join(sorted(map(re.escape,words),key=len,reverse=True))+")"
_TAIL=re.compile(r"(?!んちゃ)"+_either(TAIL)+r"|ん(?=家|ち(?!ゃ)|とこ|所)|さ(?=$|[^ぁ-ゖ]|[あぁえぇー])|殿")
_START=re.compile(_either(START)+r"|お(?=[一-龥])|ご(?=苦労|協力|連絡|確認|報告|相談|案内|自身|本人)")
_LONGER=re.compile(_either(LONGER))
_HONORED=re.compile(r"[ぁ-ん]{1,2}(?:さん|ちゃん(?!と)|くん|さま|君|様|殿|先生|先輩)")       # みな|み|さん
_HONOR=re.compile("さん|ちゃん|くん|さま")
_KIN=re.compile("(?:ばあ|じい|にい|ねえ|とう|かあ|おじ|おば)(?:さん|ちゃん)")
_COMPOUND=re.compile("[がぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽんぁぃぅぇぉゃゅょっー]|まつり|いろ|あぶら|みち|もち|とり|かめ|ねこ|なべ|やま|かわ|はま|さき|もと|むら|さわ")       # さつきばれ, さくらもち
_PET=re.compile("(?:たん|はん)(?=$|[^ぁ-ゖ]|[がはをにもとので])")
# Kanji that go with a name in front of them, and kanji that make another word with it.
_WITH=re.compile("君|様|殿|氏|達|先生|先輩|後輩|部長|課長|係長|社長|店長|会長|専務|常務|本人|自身|自体|以外|以上|用|宛|側|家|派|組|次第|経由|製|曰|的|風|系|版|対|同士|関連|関係|専用|"
                 "限定|担当|今|明日|昨日|最近|最初|最後|一人|二人|三人|大丈夫|元気|了解|本当|全然|全部|多分|絶対|結構|是非")
_JOINED=re.compile("祭|壇|鳥|形|型|人形|菊|豆|耳|似|色|酸|茸|亀|猫|辺|餅|貝|巻|肉|湯|胡椒|草|虫|園|吹雪|前線|畑|酒|茶|糖|まつり|あられ")
# A call before a name, as it is written when the name goes on in katakana: ネーユイ.
_CALLS=set("コレ ソレ アレ アト ネエ ネー ネ ネイ ネレ エット エットー ヘット ヘッド エッド ジャア ジャー マア アア アッ ウーン デモ ハイ オイ ヤア ヤー モウ ナア ナー".split())
# Words and names in katakana that look like a call or a short name with something behind it. They stay whole.
_WHOLE=("アトリエ アトム アーバン アーロン アーサー アーニャ アーノルド アーネスト クラッチ クリスチャン ジャガイモ ジャマイカ ジャスミン ジャネット ジャニス ジャミラ デリカ デリア デイリー デイジー デイトナ "
       "ハイエナ ハイカラ ハイライト ヘッドライ マリモ マージン マーリン マーサ マーヤ モーリ モーガン ネオン ネイロ ヤマハ ウンディーネ シリアル ミラクル サイクル ダイエット ダイヤル ロイヤル ランクル リンナイ レナウン トライアル").split()
_HEY=re.compile("(?:^|[^ぁ-ゖ一-龯])(?:ねえ|ねぇ|ねー|えっと|えーと|ええと|えーっと|じゃあ|はい|うん|もしもし|へい|ヘイ|おい|おーい|オイ|なあ|なぁ|こら|ほら|やあ|あの)$")
_CALLING=re.compile("(?:^|[^ぁ-ゖ一-龯])(?:ねえ|ねぇ|ねー|おい|おーい|なあ|こら|ほら|やあ|へい)$")
_KNOWN=set(TAIL)|set(START)|set(HEAD)
_BEFORE=set("今日 明日 昨日 今朝 今晩 昨夜 今 毎日 毎朝 毎晩 今週 来週 先週 今月 来月 先月 今年 来年 去年 最近 最初 最後 結局 多分 全部 一応 絶対 実際 当然 普段 時々 早速 是非 以上 以外 相変".split())
# Verbs that are names of one kanji too
_VERB_TOO=re.compile("[歩咲響輝拓湧]い[てた]|[凪紡]い[でだ]|[渡笑祈巡結舞歌登昇守勝実至悟操織敬潤茂司香薫光彩希誓綴集語誇競慕願救拾縫習匂]っ(?:た|て(?!誰|だれ|いう|名前))|[歩進望学忍結恵和慎澄涼]ん[でだ]")
_SINCE=re.compile("(?<![一-龯々])"+_either(_BEFORE)+"$")
_NOUNS=set("これ それ あれ どれ ここ そこ あそこ どこ うち みんな わたし ぼく おれ きみ あなた おまえ だれ なに なん いつ こっち そっち あっち どっち こちら そちら".split())
_FORMAL=set("こと もの とき ところ ひと ほう まま うち ため はず わけ".split())
_HOW=set("少し すこし もし しかし あまり 余り あんまり かなり やはり やっぱり つまり いきなり はっきり さっぱり すっかり しっかり ゆっくり ばっかり ばかり より たまに すぐに 特に とくに 本当に ほんとに 次に さらに 更に 非常に 意外に 割に たしかに 確かに 早起き 寝起き 二日酔い 船酔い 車酔い 一人暮らし 独り暮らし 夜更かし 片思い 肩こり 居残り 値下がり 値上がり".split())
_PARTICLES=set("は が を に へ と の も で や か な ね よ".split())
_ENDINGS=set("り る き ぎ し ち み び い て た だ な ね よ".split())         # 走|り, 困|る, でき|る|な
_GOES={word for word in (*TAIL,*START) if len(word)>1}
_LIKE_ENDS=set("ある くる ない やる うん えっと から いる いた すき うち いい".split())          # シリ|アル, ミラ|クル, ダイ|エット
_SPLIT=re.compile("すら|さえ|しか|だけ|だった|です|でした|とか|って|から|まで|より|なのに|なので|なんて|なんか|ばかり|ぐらい|くらい|ん(?=家)")      # レンナのに, リンスら
# 里な: is it the name 里奈, or a word and な? How the sentence goes on after that letter as a particle.
_PARTICLE={"な":r"の(?:[でにかはがをもだよね]|\W|$)|ん","か":r"[なもしらとっ一-龯]|\W|$","の":r"(?!さん|ちゃん|くん|さま)","は":r"(?![がをにはのもとでだ])",
           "と":r"(?![がをとだ]|です|さん|から|へ|に(?!は))","に":r"(?![がをにとだ]|です|さん)","や":r"(?![がをにはのもとで])","も":r"(?![がをにはとだ]|です|さん)",
           "ね":r"(?![がをにはのもと])","よ":r"(?![がをにはの]|も)","で":r"(?![がをのにと])","が":"","を":r"(?!(?:[^、。ぁ-ゖ]+[のい])*[^、。ぁ-ゖ]+を)","へ":r"(?![がをには])"}


_heard={}
def _said(reading):
    """How a reading in kanji is said. Windows needs a while for it, so it is asked once."""
    if reading not in _heard:
        text=Text(reading)
        said=text.said(0,len(reading))
        if not text.told:return said
        if len(_heard)>5000:_heard.clear()
        _heard[reading]=said
    return _heard[reading]

_told={}
def _ways(word):
    """How a word in kanji is said alone, and as a name."""
    ways=_told.get(word)
    if ways is None:
        texts=[Text(word),Text(word+"さん"),Text(word+"ちゃん"),Text("田中"+word)]
        ways=[t.said(p,p+len(word)) for t,p in zip(texts,(0,0,0,2))]
        if all(t.told for t in texts):
            if len(_told)>500:_told.clear()
            _told[word]=ways
    return ways


# Everyday words that some people write in kanji. Whoever registers 下さい for ください wants it wherever the word is said.
_SPELT={kana:kanji.split("・") for kana,kanji in (word.split("=") for word in """ください=下さい よろしく=宜しく こと=事 とき=時 ところ=所・処 もの=物 ため=為 ほど=程 ころ=頃 わたし=私 わたくし=私 ぼく=僕 おれ=俺 みんな=皆 みな=皆 ひと=人
ほう=方 とおり=通り まえ=前 あと=後 いま=今 きょう=今日 あした=明日 きのう=昨日 けさ=今朝 いつ=何時 いつも=何時も なぜ=何故 どこ=何処 だれ=誰 なに=何 ここ=此処 まで=迄 など=等 たち=達 また=又 さらに=更に すでに=既に すべて=全て・総て ほとんど=殆ど ぜひ=是非
いろいろ=色々 とくに=特に せっかく=折角 さすが=流石 ひとり=一人・独り あなた=貴方・貴女 ぜんぶ=全部 ぜんぜん=全然 とりあえず=取り敢えず・取りあえず いまだ=未だ だいじょうぶ=大丈夫 すこし=少し げんき=元気 ほんと=本当 けっこう=結構 おまえ=お前 おなか=お腹
おやすみ=お休み おかえり=お帰り ただいま=只今・ただ今 すてき=素敵 ごめん=御免 たしか=確か だいすき=大好き いくつ=幾つ いくら=幾ら いかが=如何 うまく=上手く・巧く いい=良い・好い・善い よい=良い・好い・善い よく=良く うち=内・家 なか=中 うえ=上 いっしょ=一緒 いっしょに=一緒に ちょうど=丁度 たぶん=多分 いちばん=一番 ほか=他・外 たとえば=例えば もちろん=勿論 とにかく=兎に角 やはり=矢張り おそらく=恐らく かならず=必ず ほしい=欲しい
おねがい=お願い・御願い ありがとう=有難う・有り難う すみません=済みません できる=出来る でき=出来 わかる=分かる・解る・判る わかり=分かり・解り・判り わから=分から・解ら・判ら わかっ=分かっ・解っ・判っ いただき=頂き いただい=頂い いたし=致し ちょっと=一寸 まず=先ず まだ=未だ もし=若し すぐ=直ぐ""".split())}
# と|いい|ます, お金を|ため|て, 眠いんだ|もの and みなと|で are other words.
_NOT_SPELT=re.compile("いい(?=ま[すしせ])|いたし(?!ま[すしせ]|[たて]|かね|方|かた)|ため(?=[てたなら口息])|ほう(?=って[おいたかる])|みな(?=と[でにへのをがは])|(?<=[んだ])(?<![一-龯々]んだ)もの(?=$|[。、！？!?ね])|ものの(?=[0-9０-９一二三四五六七八九十数])|ひとり(?=ごと)")
# For 良い and 皆 Windows tells the other way to say them, よい and みな.
_SAID_TOO={("良い","いい"),("好い","いい"),("善い","いい"),("皆","みんな"),("他","ほか"),("何で","なんで"),("未だ","まだ"),("未だ","いまだ"),("明日","あす"),("明日","あした"),("私","わたし"),("私","わたくし"),("私","あたし"),("玩具","おもちゃ")}
# What was corrected once is not meant here: 皆|様, 他|製品, 皆|口さん, 明日|菜ちゃん, 未だ|に, 程|良い
_ANOTHER_WAY=re.compile(r"\|(?:皆|私)(?:さん|さま|様|[一-龯々]{1,2}(?:さん|さま|様|ちゃん|くん|君|氏|先生))|\|他(?![一二三四五六七八九十百千数多])[一-龯々ァ-ヺA-Za-z]|\|明日[菜奈那美実花香佳](?![一-龯々])|"
                        r"\|未だ(?:に|かつて|嘗て|曾て)|(?:程|ほど)\|良い|\|良いお年")
# 黙って見る is no try, and 許し難い is not にくい.
_LOOKED=re.compile("(?:初め|はじめ|始め|全|すべ|改め|あらため|かつ|敢え|あえ|黙っ|だまっ|座っ|すわっ|立っ|並べ|離れ|離し|録画し|[横縦前上下]にし|続け|振り返っ|じっとし|拡大し|縮小し|向かっ|隠れ|寝転がっ|近づい|近付い|近寄っ|止まっ|止め)$")
_HARD=re.compile("(?:有り|あり|許し|信じ|耐え|堪え|忘れ|得|捨て|去り|想像し|理解し|認め|受け入れ|避け|近寄り|抗し|抑え|動かし|名状し|形容し|尽くし|度し|救い|容認し|承服し|離れ|犯し)$")
# Verbs and so on. For Windows they are in pieces, わか|る, and they go on: わかり|ました
_GOES_ON=set("うまく いっしょに いい よい よく ほしい できる でき わかる わかり わから わかっ いただき いただい いたし ください よろしく おねがい ありがとう すみません いっしょ".split())
# する stands behind なに, こと and あした without a particle. But ためした, ころした, なかした are verbs.
_DOING=re.compile("し(?:ま[すしせ]|た[いくかっら]|な[いきくさ]|[てよろ]|と[くい]|ちゃ)|した|する|すれば")
_BEHIND_WORDS=set("たち など まで ほど".split())
# These are in names as well, but alone they do not tell one.
_BESIDE=set("丞介伽佐倫凌宇宙彦斗旭昊暖朱柊桐椛椿橘毬汐漣澪煉燐玖珀珠琥瑞瑶環祈祢紬綸羅翼耀芹苺菫蘭虹蛍蝶輔透陸雛雫霞鞠鳳鷹黎若緒久")
def spelt(word,written,more=""):
    """The same everyday word with more kanji: ください and 下さい"""
    return written+more in _SPELT.get(word+more,())

# 伸ばす, 上がった, 明ける, 延びて: verbs, whatever names there are with this kanji
_VERB=re.compile("[一-龯々](?:[ぁ-ゖ]{1,2}[うくぐすつぬぶむる]|[ぁ-ゖ]{0,2}(?:っ[たて]|ん[だで]|い[ただ]|し[たて]|な[いく]|なかった|ました?|ます|れば|よう)|[ぁ-ゖ]?[えけげせてねべめれきぎじちにびみり][たて])")

_MORE="[ぁ-ゖ]{0,2}(?:ば(?:いい|よい|よかった)|(?:づら|にく|やす)(?:い|く|かった)|すぎ[るたて]|た(?:い|く|かった)|[ちじ]ゃ(?:う|った|って)|(?<=[っん])[とど](?:く|こう)|(?<=[いきぎしじちびみりえけげせてねべめれ])(?:そう|(?:始|続|終|直)[ぁ-ゖ]{1,3}))"          # 測ればいい, 取りづらい, 会い始める. Not 犬から始める
def _a_verb(word):
    """伸ばす, but not 小はる: there Windows sees はる begin."""
    if re.fullmatch("[一-龯々]"+_MORE,word):return True
    words=_VERB.fullmatch(word) and reader.words(word)
    return bool(words) and not any(start for _,_,start in words[1:])

def nameable(word):
    """Can this be the name of somebody or something? 結衣, 舞りん, みお, ミナト and Nico. But not 人工, 部, 二本 or 直す."""
    if word in _NAME_ALONE or word in _NAMELIKE or len(word)>1 and word in _NAMED_SO:return True
    if word in COMMON or word in _KNOWN or word in _NO_NAME or word in _ONE or _FORMS.fullmatch(word) or _COUNTED.fullmatch(word):return False
    kanji=_KANJI.findall(word)
    return all(c in _NAMING or len(word)>1 and c in _BESIDE for c in kanji) and not _a_verb(word) if kanji else bool(re.fullmatch("[ぁ-ゖァ-ヺー・]{2,}|[A-Z][A-Za-z]*[a-z][A-Za-z]*",word))

# How names are said, two letters or more: まい, りん, みお
_UNITS={kana for ways in _IN_NAMES.values() for kana in ways if len(kana)>1 and kana!="さん"}|set(_NAMED_SO.values())
@functools.lru_cache(1000)
def kana_name(word):
    """A name in hiragana: まいりん is まい and りん, いちか is いち and か, and みおっち is みお. Not so これ, ました and あした"""
    if not re.fullmatch("[ぁ-ゖー]{2,9}",word) or not nameable(word) or _TAIL.fullmatch(word) or _START.fullmatch(word):return False
    word=re.sub("(?<=..)(?:っち|ぴょん|にゃん|ぽん|たん|ぴー?|のん|(?<=..み)ん)$","",word)
    def unit(part):return part in _UNITS
    return (unit(word) or any(unit(word[:i]) and (unit(word[i:]) or word[i:] in tuple("かこなみきのねとやたまりえさほはよゆ")) for i in range(2,len(word)))
        or word[0] in "あこちまみさゆのひほりなやと" and unit(word[1:]))

def plain(word):
    """An everyday word in kanji. A rule for it changes it wherever it is said: 人口, 分, 二本. Not so 美緒 or 類椅子"""
    if not _KANJI.search(word):return False
    if len(word)==1:return word not in _NAMING or word in _ONE or word in COMMON
    return bool(_COUNTED.fullmatch(word)) or not nameable(word) and len(reader.words(word) or (word,))==1

def fewer_kanji(word,written):
    """Kanji became kana and nothing else: 下さい and ください, 御願い and お願い, 申込み and 申し込み. Not 遥か and 遥."""
    rest=iter(_KANJI.findall(word))
    return (bool(_KANJI.search(word)) and word!=written and bool(re.fullmatch("[一-龯々]*[ぁ-ゖァ-ヺー][一-龯々ぁ-ゖァ-ヺー]*",written))
            and all(c in rest for c in _KANJI.findall(written)))


def undotted(kana):return re.sub("[\u3099\u309a]","",unicodedata.normalize("NFD",kana)).translate(str.maketrans("ツチ","スシ"))          # ヅ is ズ in sound()

def same_sound(said,meant,goes_on=False):
    """このころ for この頃 is このごろ, and みつらい for 見辛い is みづらい: inside of a word a letter gets its two dots.
    At the beginning it is another word, unless the word before goes on into it."""
    signs=lambda kana:unicodedata.normalize("NFD",kana[:1])[1:]
    return said==meant or (said[:1]==meant[:1] or goes_on and (not signs(said) or signs(meant)=="\u309a")) and undotted(said)==undotted(meant)          # but 気付き is not 気つき

def same_word(heard,written):
    """時 and とき, and 頃 and ごろ: behind another word it is said with two dots."""
    return respelt(heard,written) or bool(re.match("[ぁ-ゖ]",written)) and respelt(heard,unicodedata.normalize("NFD",written)[0]+written[1:])

class Kept:
    """What Windows told of the last words and sentences. It needs 3 ms for each, and one correction asks for the same ones ten times."""
    def __init__(self,reader):self.reader,self.told=reader,{}

    def words(self,text):
        found=self.told.get(text)
        if found is None:
            found=self.reader.words(text)
            if len(self.told)>=300:self.told={}
            if found is not None and len(text)<200:self.told[text]=found
        return found

reader=Kept(reader)

class Text:
    """A text, and what the rules ask about it. Where its words are comes from Windows."""
    def __init__(self,text):
        self.text=text
        self.key,self.begin,self.end=flat(text)
        self._words=None
        self.told=True          # Windows told where the words are
        self.starts=set()       # where a phrase begins, for Windows: 使え|る|か is one phrase
        self.begins=set()       # where one of the registered readings stands
        self.named=set()        # where a word that was found ends

    @property
    def words(self):
        """[(begin, end, how it is said)]"""
        if self._words is None:
            found=reader.words(self.text)
            if found is None:       # Windows does not tell: a word ends where the script changes
                self.told=False
                found=[(m[0],m[0],True) for m in re.finditer(r"[ぁ-ゖゝゞー]+|[ァ-ヺーｦ-ﾟ]+|[一-龯々]+|[^\W\dぁ-ヺーｦ-ﾟ一-龯々]+|\d+|.",self.text,re.S)]
            self._words=[];at=0
            found=list(found)
            for i,(shown,said,start) in enumerate(found):
                if start:self.starts.add(at)
                if shown in ("凛と","凜と"):          # 凛と|話す, 凛と|か|舞
                    self._words.append((at,at+1,"りん"))
                    at+=1;shown=said="と"
                    if found[i+1:i+2] and found[i+1][0]=="か":
                        shown=said="とか";found[i+1]=("","",False)
                if not shown:continue
                self._words.append((at,at+len(shown),said))
                at+=len(shown)
        return self._words

    def border(self,p):
        return p in (0,len(self.text)) or any(a==p for a,_,_ in self.words)

    def around(self,p):
        """The word that would be cut at p."""
        return next(((a,b) for a,b,_ in self.words if a<p<b),None)

    def said(self,a,b):
        """How this part is said, for the sound of it."""
        whole="".join(said if x>=a and y<=b else self.text[max(a,x):min(b,y)] for x,y,said in self.words if x<b and y>a)
        # k for ケイ, ゆいp for ゆいぴー
        whole=re.sub("(?<![A-Za-zＡ-Ｚａ-ｚ])[A-Za-zＡ-Ｚａ-ｚ]{1,3}(?![A-Za-zＡ-Ｚａ-ｚ])",lambda m:"".join(LETTERS[c] for c in flat(m[0])[0]),whole)
        return sound(flat(whole)[0])

    def respelt(self,a,b,written):
        """下さい and ください, 御願い and お願い, 時 and とき: the same word, only spelt in another way. That is right wherever the word stands."""
        word=self.text[a:b]
        if spelt(word,written):return self.itself(a,b,written)
        if not fewer_kanji(word,written):return False
        if self.about(a,word,written):return True
        if word[0]=="て" and _KANJI.match(word,1):          # や|って|見る for やってみる, but not in 初めて|見る and 黙って|見る
            if _LOOKED.search(self.text[:a]):return False
            a,written=a+1,written[1:]
        if not self.border(a):return False
        if (word,written) in _SAID_TOO:return self.border(b) and not (written!="いまだ" and _ANOTHER_WAY.search(self.text[:a]+"|"+self.text[a:]))
        meant=sound(flat(reading_of(written) if _KANJI.search(written) else written)[0])
        if self.border(b):return same_sound(self.said(a,b),meant,self.goes_on(a,word,written))
        return word in ("誰","何") and self.text[b] in "かも" and any((x,y)==(a,b+1) and sound(flat(kana[:-1])[0])==meant for x,y,kana in self.words)          # 誰か is one word for Windows

    def inside(self,a,b,written):
        """One kanji can be a name and a piece of an everyday word: 歩|いて, 渡|って, 静|か, 健|やか, 私|達"""
        t=self.text;word=t[a:b]
        if word=="達" and re.search("(?:[一-龯々]|あなた|わたし|あたし|ぼく|おれ|うち|いつ|やつ|おまえ|きみ|ひと|こども|さん|ちゃん|くん)$",t[:a]) and not _SINCE.search(t[:a]) and not re.match("さん|ちゃん|くん|君|様",t[b:]):return True
        y,kana=next(((y,kana) for x,y,kana in self.words if x<=a<y),(b,""))
        if re.fullmatch("[やら]?か",t[b:y]):return undotted((reading_of(written) or written)+t[b:y]) not in (undotted(kana),undotted(reading_of(t[a:y])))          # but 温|か is あたた|か
        return y==b and bool(_VERB_TOO.match(t,a))

    def about(self,a,word,written):
        """七時頃 is しちじごろ. Windows reads ころ now and then, and 三|時頃 is cut."""
        return (word,written)==("頃","ごろ") and bool(re.search("[0-9０-９一二三四五六七八九十時分日月年朝昼晩夜方半末初旬見手近今食先中春夏秋冬]$",self.text[:a]))

    def goes_on(self,a,word,written):
        """分かり|辛い, 来週|頃 and 話し|振り are one word, and the second part gets two dots. Not so 仕事が|辛い, 毎日|辛い, とき|辛い, その|頃 and 寝た|振り. 食べっ|振り gets a ring"""
        before=self.text[:a]
        if "\u309a" in unicodedata.normalize("NFD",written[:1]):return before[-1:]=="っ"
        if word=="中":return False          # 来週|中 is ちゅう, and 一日|中 is じゅう: Windows knows
        if word[-1]!="い":return self.stem(a) or bool(re.search("[一-龯々]$",before))
        verb=re.search("[一-龯々][ぁ-ゑん]{1,3}$|[ァ-ヺーA-Za-z]し$|[見着寝出]$|(?:やり|わかり|もらい|つかい|とり)$",before)
        if not verb or before[-1]=="に" or re.search("[^一-龯々][てで]$",before):return False
        return (len(verb[0])<2 or self.stem(a)) and (script(verb[0])!="h" or self.border(verb.start())) and not any(verb.start()<z<a and before[z:] not in ("し","りし") for z in self.starts)

    def itself(self,a,b,written):
        """まず is 先ず where it stands as a word. Not so in 飲|ま|ず, まず|い and ひとまず, and わたし is another word in 引き|わたし."""
        t=self.text;word=t[a:b]
        if _NOT_SPELT.match(t,a):return False
        if word=="いたし" and self.border(a) and re.match("[たて]",t[b:]):return True          # お待ち|いた|して|おります
        if word in _GOES_ON:return self.border(a) and (self.border(b) or word in ("わかっ","いただい") and bool(re.match("[たて]",t[b:])))          # わか|って
        polite=t[a-1:a]=="お" and word in ("いくら","いくつ","ひとり")
        x,y,_=next(w for w in self.words if w[0]<=a<w[1])
        if x<a and not polite and not re.fullmatch("[こそあど][のれ]|もう",t[x:a]):return False          # それ|ほど is one word for Windows
        if word in ("おやすみ","ごめん","おかえり") and t.startswith("なさい",b):return True
        if y<b or y>b and t[b:y] not in (("か",) if word in ("なに","だれ","どこ","なぜ","いくつ","いくら") else ("でも",) if word=="いつ" else ("に",) if word in ("まで","ため","いまだ") else ("ずつ",) if word=="すこし" else ()):return False
        behind=next((t[p:q] for p,q,_ in self.words if p==b),"")
        if word=="おなか" and re.match("す[いか]|へっ|い[たっ]|ぺこ",t[b:]):return True
        if re.match("[ぁ-ゖー]",behind) and not (_TAIL.fullmatch(behind) or self.endings(b) or _START.match(t,b) or re.match("ご[一-龯々]",t[b:]) or b in self.starts and len(behind)>1
                or word not in ("ため","ころ","みな","ほか","なか","うえ") and _DOING.match(t,b)):return False
        before=next((t[p:q] for p,q,_ in self.words if q==a),"")
        if re.fullmatch("[ぁ-ゖ]",before) and a-1 in self.starts and not polite:return False          # な|まえ
        if word in _BEHIND_WORDS and x==a and (not before or script(before[-1])=="-" or before in _PARTICLES):return False
        if word in ("わたし","ぼく","おれ") and before and (self.stem(a) or script(before[-1])=="c" and before not in _BEFORE):return False
        if word=="うち":return bool(re.search("(?:[のるいた]|[一-龯々][うくすつぬぶむぐ])$",t[:a]))==(written=="内") and not (written=="家" and behind in ("の","ら"))          # 今の内, 家に帰る
        return True

    def unlike(self,a,b,written):
        """The same kanji, and another word: 様に in 田中様に is not ように, and 主に in 持ち主に is not おもに."""
        word=self.text[a:b]
        if not fewer_kanji(word,written) or nameable(word) or len(_KANJI.findall(word))==len(_KANJI.findall(written)):return False
        if word[0]=="難" and _HARD.search(self.text[:a]) or word[0]=="て" and _KANJI.match(word,1) and _LOOKED.search(self.text[:a]):return True          # 許し|難い is ゆるしがたい
        # 類椅子 for ルイス was only misheard. But 読み辛い for づらい is つらい, and 仕事が辛い stays.
        if not same_word(word,written):return False
        if (word,written) in _SAID_TOO:return not self.respelt(a,b,written)
        if self.about(a,word,written):return False
        if word in tuple("方訳物者所目手先事上道場口様主店屋時") and self.stem(a):return True           # やり方, 申し訳
        if word[0]=="様" and re.search("[のるたうくすつぬぶむな]$",self.text[:a]) or word[0]=="難" and self.stem(a):return False          # いつもの様に, 話し難い
        parts=[x for x in self.words if x[0]<b and x[1]>a]
        said=lambda:sound(flat("".join(kana for _,_,kana in parts))[0]);meant=lambda:sound(flat(reading_of(written) or written)[0])
        if same_sound(said(),meant(),self.goes_on(a,word,written)):return False          # 穴埋め for 穴うめ
        same=len(os.path.commonprefix([word,written]))
        if same and _KANJI.match(word,same):a,written=a+same,written[same:]          # 三時|頃: 三時 has another reading where it stands alone
        else:same=0
        parts=[x for x in self.words if x[0]<b and x[1]>a]
        said,meant=said(),meant()
        if same:said,meant=undotted(said),undotted(meant)          # 薬|切れ is くすりぎれ
        # それ|程 and 何故|なら are one word for Windows.
        return not (same_sound(said,meant) or parts[0][0]<a and said.endswith(meant) or parts[-1][1]>b and said.startswith(meant) or parts[0][0]<a and parts[-1][1]>b and meant in said)

    def stem(self,a):
        """A verb goes on into the word at a: やり|方, 言い|訳, やり|直す. Not その|方, 高い|方 or 困った|時"""
        if not re.search("[きしちにひみりぎじぢびぴえけせてねへめれげぜでべ]$|[言使買洗思違扱払合吸食歌笑争願習誘追負拾縫舞迷祝競補占添養雇救通戦狙]い$|(?:もら|つか|はら|ひろ|あら|しま|つきあ)い$",self.text[:a]):return False
        last=next((self.text[x:y] for x,y,_ in self.words if y==a),"")
        if last in ("し","りし") and re.match("[一-龯々ァ-ヺーりけげ]",self.text[a-2:a]):return True          # 探|し|辛い, 見積り|し|辛い
        return not any(last in words for words in (TAIL,HEAD,_NOUNS,_PARTICLES,_HOW))

    def off(self,said,a,b):
        """How many letters of the reading are said differently in what is written from a to b."""
        way=self.said(a,b)
        if way==said:return 0
        off=distance(said,way)
        if _KANJI.search(self.text[a:b]):
            alone,*named=_ways(self.text[a:b])          # 心 alone is こころ, in 心さん it may be しん
            off=min(off,distance(said,alone))
            if off>1 and (said in named or len(self.text[a:b])<6 and _off_by_name(said,self.text[a:b])<2):off=1           # 廉 is かど, and in 廉ちゃん it is れん. 朱里 can be あかり
        return off

    def idiom(self,a,b):
        return any(m.start()<=a and b<=m.end() and not (m.span()==(a,b) and m[0] in _ONLY_WHOLE and not _NO_CALL.match(self.text,b)) for m in _ONLY.finditer(self.text))

    def joined(self,a,b):
        """One everyday kanji behind others makes a word with them: 参照先. Not in 今日陸に."""
        t=self.text
        if b-a>1 or a==0 or t[a] not in COMMON or script(t[a-1]) in "h-":return False
        return not any(y==a and t[x:y] in _BEFORE for x,y,_ in self.words)

    def phrased(self,a,b):
        """部屋|の|中は and 音|は|もう少し: a particle is in it, and no name is meant, 野中 or 乙葉"""
        t=self.text
        title=_HONOR.match(t,b)
        if title and self.border(title.end()):return False          # 彩ね|さん. But not 音は|さんざん
        if re.search("[一-龯々][のがつ][一-龯々]",t[a:b]) and not _CALLED.match(t,b):return True          # 木の下 for 木下
        for x,y,_ in self.words:
            if a<=x and y<=b and y-x==1 and t[x] in _PARTICLES:
                if x==a:
                    if script(t[a-1:a] or "-")!="-":return True
                elif y<b:
                    if t[x] not in "かなねよ":return True          # 美|な|子
                elif re.match(_PARTICLE[t[x]],t[b:]) or _START.match(t,b):return True
        return False

    def name_in_kanji(self,a,b,written):
        """Other kanji for the same name, 日奈 or 舞凛: nothing around has to tell that somebody is meant."""
        word=self.text[a:b]
        if self.idiom(a,b) or word in COMMON or word in _KNOWN or word in _ONE or word in _NO_NAME:return False
        if one_shape(word)==one_shape(written) or word in _NAME_ALONE or b-a>1 and all(c in _NAMING for c in word):return True
        # 舞りん and まい凛 for 舞鈴: one half is written in kana. 優しい for 優 is no name.
        half=re.fullmatch("([一-龯々]*)([ぁ-ゖァ-ヺー]+)([一-龯々]*)",word)
        if not half or bool(half[1])==bool(half[3]) or len(written)<2 or len(self.said(a,b))<4:return False
        return all(c in _NAMING for c in half[1]+half[3]) and hiragana(half[2]) in _IN_NAMES.get(written[-1 if half[1] else 0],())

    def person(self,a,b):
        """The text around tells that somebody is meant, or something that has a name."""
        t=self.text;word=t[a:b]
        if self.idiom(a,b) or _WHEN.match(t,a):return False
        everyday=word in COMMON or word in _KNOWN or word[0] in "おご" and (word[1:] in COMMON or word[1:] in _ONE)
        if everyday and re.fullmatch("[ぁ-ゖー]+",word):return self.person_in_kana(a,b)
        everyday=(everyday or word in _ONE) and word not in _NAMELIKE
        if everyday and _THIS.search(t,max(0,a-4),a):return False
        # 陸、そのフォルダは消さないで。　最初から説明して、陸。
        if (not t[:a].strip("、。 　") or t[a-1] in "。！？!?") and _REQUEST.match(t,b) or _ANSWERED.search(t,max(0,a-2),a) and not re.match(r"[^。！？!?\s]",t[b:]):return True
        if word in _BODIES:return bool(_CALLED.match(t,b))
        if _ASKED.match(t,b):return True
        if _FORMS.fullmatch(word):return bool(_NO_WORD.match(t,b) or word[-1]=="い" and _GIVEN.match(t,b))
        if everyday and word not in _SILENT:return False
        return bool((_ALIVE if everyday else _NAMED).match(t,b) or _ROLE.search(t,max(0,a-14),a) and not re.match("[^でだとぐくしかさ。？?]",t[b:]))

    def person_in_kana(self,a,b):
        """かい, ゆう, なお are names, and everyday words much more often."""
        t=self.text;word=t[a:b]
        if word in ("みな","みんな"):return bool(re.match("ちゃん(?!と)|くん|君|ったら|ってば",t[b:]))      # 皆さん, 皆に伝えて
        if _CALLED.match(t,b):return True
        first=a==0 or script(t[a-1])=="-"
        if first:
            if word in _IN_KANA and not t[b:].strip("、。！？!? 　") and not t[:a].strip("、。！？!? 　"):return True          # the word alone
            if word in _NO_BEGINNING and re.match("[、。？?！!がはをのへ]|も(?!し)|で(?!も)|"+_TO+"(?:"+_TASK+")",t[b:]):return True
            if _GREETED.search(t[:a]) and re.match("[。！？!?]|$",t[b:]):return True          # おはよう、さえ。
            if word not in _INTERJECTIONS and re.match("、 ?"+_GREETING,t[b:]):return True           # さえ、おはよう
        if word in ("かい","ゆう","ひま","げんき","つよ") and first and re.match("、[^、。]{1,12}(?:[てでよねなう]|[。？?]|$)",t[b:]):return True         # かい、おいで
        if (word in _IN_KANA or word in ("かな","みな","あさ","かつ")) and _CALLING.search(t[:a]) and re.match("[、。？?！!]|$",t[b:]):return True       # ねえなお、
        if word=="さえ" and re.match("[がをはのへ]|[にと](?!も)",t[b:]):return True          # 昨日さえが: behind the particle さえ stands nothing of this
        if word in ("かい","ゆう","なお","かな","さえ","とも") and a-1 in self.named and t[a-1] in "とや" and re.match("[でがはもにをと]",t[b:]):return True        # 健とかいで
        if not first and not (t[a-1] in "はがをにへやも" and (self.border(a) and self.border(a-1) or a-1 in self.named)):return False          # 行くように伝えて
        return bool(_KANA_NAMED.match(t,b))

    def by_chance(self,a,b):
        """Everyday words side by side have the letters of a name: それ|は|まだ, 作|り|ながら, 私|の|だ|よね, うち|の|会社"""
        t=self.text;words=self.words
        if any(x<b<y and t[x:y]=="ながら" for x,y,_ in words):return True
        i=next(i for i,(x,y,_) in enumerate(words) if x<=a<y)
        x,y,_=words[i]
        before=t[words[i-1][0]:a] if x==a and i else ""
        # The end of a word: 使え|る|か, つなが|り|か, 大事|なのは. But 覚えてる|の|かなた
        if (before and a not in self.starts and script(before[-1]) in "hc" and before not in HEAD and not _HEY.search(t[:a]) and not _CALLED.match(t,b)
                and not any(e==a or t[e:a] in HEAD for e in self.named if e<=a)):return True
        if x==a and y==a+1 and b-a==3 and t[a] in "あなすくいや" and t[a+1]=="る" and t[a+2] in "とかなのもがはし" and self.border(a+2):return True         # 時間が|あ|る|と
        if y<b and x==a and i and not _CALLED.match(t,b):
            first,rest=t[a:y],t[y:b]
            if script(before[-1])!="-":
                if first in _FORMAL and before[-1] in "るたいなのうくすむぐぶぬつ":return True
                if first in _ENDINGS and (len(before)==1 and script(before)=="c" or before in ("でき","でて","おき","いき","やり","あり","なり")):return True
                if first in _PARTICLES and (before not in _BEFORE and (before not in _KNOWN or before in _NOUNS) or len(rest)>1 and rest in _KNOWN):return True
        # 彩の会社 is much more often said than 彩乃会社.
        return t[b-1]=="の" and b-a>2 and b<len(t) and script(t[b]) in "cka" and any(p==b-1 for p,_,_ in words) and not _WITH.match(t,b)

    def compound(self,a,b):
        """クロードコード has the name in it. クラウドサービス is a word of its own."""
        t=self.text
        return b in self.begins or bool(_SUITS.match(flat(t[b:b+12])[0])) or flat(t[a:b])[0] not in _THINGS and self.border(b)

    def fresh(self,p):
        """Something new can begin here."""
        t=self.text
        return (p>=len(t) or p in self.begins or script(t[p])!="h" or bool(_TAIL.match(t,p) or _START.match(t,p))
                or any(a==p and b-a>1 for a,b,_ in self.words))

    def endings(self,p):
        """What follows a name is here, and then something new."""
        t=self.text
        m=_TAIL.match(t,p)
        while m:
            if self.fresh(m.end()):return True
            m=_TAIL.match(t,p,m.end()-1) if m.end()-p>1 else None
        return False

    def only_endings(self,p,q):
        while p<q:
            m=_TAIL.match(self.text,p)
            if not m:return False
            p=m.end()
        return p==q

    def before_hiragana(self,a,b,ends):
        """A word in hiragana can begin at a, with hiragana or kanji in front of it."""
        t=self.text
        if self.border(a):
            if t[a:b]=="まい" and t[a-1] in "るうくすつぬむぶぐ":return False         # あるまい
            # 寝れん: a verb in pieces of one letter
            return not (script(t[a-1])=="c" and t[b-1]=="ん" and all(y-x==1 for x,y,_ in self.words if a<=x<b))
        if _HEY.search(t[:a]):return True       # ねえみお is ね|えみお for Windows
        x,y=self.around(a)
        before=t[x:a]
        last=max((e for e in ends if e<a),default=a)
        if t[last:a] in ("とか","って","から","や","と","ちゃん","さん","くん","さま"):return True          # かずや|と|かれな|とかも
        if b-a>=4 or b-a==3 and "ー" in t[a:b]:          # まいりん|も|るいす is まいり|んもる|いす for Windows
            m=re.search("([ぁ-ゖー]{2,9}?)(?:さん|ちゃん|くん|さま)?(?:とか|から|って|[とやもかのはがをにへで])$",t[max(0,a-14):a])
            if m and any(kana_name(m[1][i:]) for i in range(len(m[1])-1)):return True
        if t[x:y] in _KNOWN or before not in HEAD:return False
        if len(before)>1 or x in ends:return True
        return b-a>=4 or y!=b and (b-a>=3 or x>0 and script(t[x-1]) in "kcad" and y<b)        # not のれん

    def behind_hiragana(self,a,b):
        """A word in hiragana can end at b, with hiragana or kanji behind it."""
        t=self.text
        cut=self.around(b)
        if script(t[b])=="c":
            if cut:return cut[0]>a and bool(_WITH.match(t,b))
            return bool(_WITH.match(t,b)) or not _JOINED.match(t,b)
        if _HONORED.match(t,b) and not _HONOR.match(t,b) and not _KIN.match(t,b):return False
        m=_LONGER.match(t,a)
        if m and m.end()>b and self.border(m.end()) and not (m[0]=="さらに" and t[m.end():m.end()+1]=="も"):return False
        if cut and t[cut[0]:cut[1]]=="そうまで":return False
        first=a==0 or script(t[a-1])=="-"
        if b-a>=4 and not (cut and t[cut[0]:cut[1]] in _KNOWN):        # A long name is no accident. But まい|りんご and リンク|する are.
            m=_LONGER.match(t,cut[0]) if cut else None
            if m and m.end()>b:return False
            if cut and t[cut[0]:cut[1]] in COMMON:return self.endings(b) and self.only_endings(b,cut[1])          # まおと|りこ|と
            return self.endings(b) or bool(_START.match(t,b)) or self.goes_with_names(a,b)
        if cut:
            x,y=cut
            # かえで|も is not かえ|でも if かえで is a name. But さくら|ばかり is not さくらば|かり.
            if t[x:y] in _KNOWN:
                sure=b-a>=3 or _KANJI.search(t[a:b]) or first and x-a==1          # no text begins with な|なに
                return bool(sure) and (t[a:x] not in _KNOWN or first and x-a==1) and t[b:y] in ("も","は","を","が","に","へ","の","で") and self.fresh(y)
            m=_TAIL.match(t,x)
            if x>a and m and m.end()>b and (t[a:x] in _KNOWN or t[a:x] in COMMON):return False         # あ|る|までに is no あるま
            m=_TAIL.match(t,b)
            if m and self.endings(b) and (m.end()>=y or self.only_endings(b,y)):return True
            # まおいる？ and 今日けんたいる？
            return (first or any(q==a and (t[p:q] in _BEFORE or t[p:q] in HEAD) for p,q,_ in self.words)) and bool(re.match(r"(?:いる|いた|いない|おる|おった|おらん|おらへん)(?:[？?。、よのかね]|$)",t[b:]))
        return self.endings(b) or bool(_START.match(t,b) or _PET.match(t,b)) or b-a>=3 and self.goes_with_names(a,b)

    def goes_with_names(self,a,b):
        """Windows does not know the name, まいり|んむっちゃ. With another one in its place it sees where a word begins: 田中|むっちゃ"""
        t=self.text
        if t[b] in "んっゃゅょぁぃぅぇぉーゎ":return False
        words=reader.words("田中"+t[b:b+12]) or []
        if len(words)<2 or words[0][0]!="田中":return False
        word=words[1][0]
        if b-a<4:return len(word)>1 and word not in COMMON and not _COMPOUND.match(word) and self.border(b)          # くれ|は|する
        return len(word)>1 or word not in "ごぎぐげぼぶべびばぞずじぜざぱぴぷぺぽいうえお"


# How much less likely than the written text a word may be, by the letters of its reading (2, 3, 4 and more).
# Measured with 3,500 spoken sentences.
_NAMES=-12.5             # what was written is said in the same way, and somebody is named. uchigiki_audio tells of nothing below -12
_SAME=(-11.5,-11.5,-11.5)       # what was written is said in the same way
_CUT=(-8,-8,-11)                # and Windows sees no end of a word there
_MEANT={1:(-7,-9,-9.5),2:(-7.5,-7.5,-9)}        # one letter is said differently, or more. Somebody is addressed or named
_KANA={1:(-5.5,-7.5,-8.5),2:(-5,-6.5,-8.5)}
_SIGNS={1:(-7.5,-8.5,-9.5),2:(-5,-6.5,-8.5)}    # kanji were written
_EVERYDAY=-2.5          # an everyday word that is said in the same way was written
_KANJI_SAME=-8.5        # kanji that are said like the name, and nobody is named: 公平 for 航平, 敬語 for 圭吾
_JAPANESE=-5.0          # what was written is Japanese as it stands, or it holds more than the reading
_PIECES=-6.0            # nothing of the reading is in it, and somebody is named or it is no word: 天音ちゃん
_OTHER=-3.5             # nothing of the reading is in what was written
_ORDINARY=-1.5          # one of the words of the lists above was written, and it is said differently
_NOT_SAID=re.compile(r"[\s、。,.!?！？]+")


# The letters are the reading, are said like it, have a longer end, are one kanji that was corrected once, or are what is written.
_READING,_SAID_SO,_LONGER_END,_ONE_SIGN,_WRITTEN=range(5)

_ENDS=r"(?=$|[、。！？!?\s])"
_MANNERS="ま[すしせ]|た[いくかがけ]|ながら|つつ|そう|やす|にく|づら|なさい|に[行来いき]|すぎ|過ぎ|始め|はじめ|(?:続|つづ)け(?!に)|終わ|終え|忘れ|わすれ|(?:直|なお)[さしすせそ]|っぱなし"
_POLITE=f"{_MANNERS}|{_ENDS}"
_NOT="な(?:[いかくけ]|きゃ)"
_ONE_ROW=f"る|[たて]|{_NOT}|れ[ばるたてなま]|られ|させ|よう|ろ|ず|ちゃ|と[くいこ]"          # 変え|る, 変え|られる
# って, んで and る do not tell how a verb goes on. 言って is 言|う, and 行って is 行|く. 1: 着|る, 着|た
_ROWS={}
for _row,_signs in (("る","取撮採捕執獲乗載送贈移写映治直残去折織張貼盛刈駆切減要煎寄因剃反擦刷絞搾上登昇計測図量謀回周触成鳴為振降帰返蹴知走滑握縛削割掘彫釣塗配渡参踊眠怒光香薫茂散照練殴作造創限至曲破巡廻困祈罵湿飾蘇遡障終黙悟狩焦粘謝誤遮売入通繰揺張奉葬賜守"),
        ("う","言云買飼会合遭逢追負思想使遣洗習倣酔沿添吸舞競払救拾食喰雇養縫迷願笑歌唄争扱誘狙奪問訪補襲覆失商占祝呪漂伺疑違揃通繕纏匂向味賑"),
        ("つ","持待立経建絶断発打撃討勝放保起裁"),("む","読詠済住棲積摘詰組汲酌込混編噛咬止病産生膿揉休進飲呑踏盗望頼挑刻包沈畳拝痛傷悩憎恨楽悔悲苦惜親噤歩謹慎染澄恵臨囲挟"),
        ("ぶ","呼飛跳学遊運結選並叫喜転忍尊貴偲及浮"),("ぬ","死"),("行","行逝往"),("く","着開空付突引弾書描聞聴効利"),("1","着居見観診視看煮似射鋳寝経得出干来")):
    for _sign in _signs:_ROWS[_sign]=_ROWS.get(_sign,"")+_row

# Verbs of their own, and not what can be done: 荷物を|詰めて says nothing of 荷物を|積んで, and 服を|変えて nothing of 服を|買って. But 撮れない is a form of 撮る.
_ERU=set("開け 空け 明け 付け 着け 続け 届け 進め 勧め 薦め 奨め 詰め 止め 停め 留め 辞め 染め 沈め 緩め 痛め 傷め 立て 建て 育て 並べ 添え 終え".split())
@functools.lru_cache(300)
def _forms(end,one="",two=""):
    """What may follow the kanji in the forms of this verb. る: 取|らない, 取|ります, 取|れば, 取|った. める: 治|めて. い: 暑|く, 暑|かった
    Not 取|り込む, 見|つける and 立て|かける, those are other verbs. None: it is no form. one, two: the kanji that was heard, and the one that is meant"""
    ways=[];known=[_ROWS.get(k) for k in (one,two)]
    unsure=end[0] in "っん"
    own=end[1:2]!="ば" and (None in known and end[0]!="せ" or bool({one+end[0],two+end[0]}&_ERU))
    def both(row):return all(k is None or row in k for k in known) or not unsure and row!="1" and end[0] not in "るれ"          # 直|さない can only be 直す
    if unsure:ways.append(f"{end[0]}(?:[ただてで]|[ちじ]ゃ|[とど][くいこ])")
    for row,past in (("らりるれろ","っ[たて]"),("たちつてと","っ[たて]"),("わいうえお","っ[たて]"),("かきくけこ","い[たて]"),("かきくけこ","っ[たて]"),("がぎぐげご","い[だで]"),("さしすせそ","し[たて]"),("なにぬねの","ん[だで]"),("ばびぶべぼ","ん[だで]"),("まみむめも","ん[だで]")):
        a,i,u,e,o=row;goes=(u,past)==("く","っ[たて]")
        # 取|る, and 止|ま|る with one more sign before the ending
        stem=end[0] if len(end)>1 and end[0] in "わらかがさたなばまそころやごぼ" else ""
        way=f"{a}(?:{_NOT}|[ずぬれ]|{'(?!せ)' if a=='わ' else 'せ'})|{i}(?:{_POLITE})|{u}|{e}(?:[るたてばず]|{_NOT}|ま[すしせ]|そう|よ?{_ENDS})|{o}う|{past}|{past[0]}(?:[ちじ]ゃ|[とど][くいこ])"
        if re.fullmatch(f"(?:{way}).{{0,9}}",end) and not (own and end[0]==e) and (all(k and "行" in k for k in known) if goes else both(u)) and not (unsure and None in known):ways.append(way)
        if stem and re.fullmatch(f"(?:{way}).{{0,9}}",end[1:]) and not goes and (end[1] not in "っん" or u==("う" if one in "向味賑" else "る")):ways.append(f"{stem}(?:{way})")
    alone=all(k and "1" in k for k in known) and re.fullmatch(f"()(?:{_ONE_ROW}|{_MANNERS}).{{0,9}}",end)          # 見|てる is no verb like 捨て|る
    stem=alone or re.fullmatch(f"([いきぎしじちにびみりえけげせぜてでねべめれ]?)(?:{_ONE_ROW}|{_MANNERS}).{{0,9}}",end)
    if stem and (stem[1] or both("1") and (None not in known or re.fullmatch(f"[たて](?:[らりもるた]|い[るたまなてく])?|{_NOT}.?|ま[すしせ].?|よう",end))):ways.append(f"{stem[1]}(?:{_ONE_ROW}|{_POLITE})")
    if re.fullmatch("い|く|くて|くな.{0,5}|かった.{0,3}|ければ|そう.?|すぎ.{0,3}",end):ways.append("い|く|かっ[たて]|かろ|けれ|そう|すぎ|さ(?=[がはをのも])")
    return re.compile("|".join(ways)) if ways else None

_BETWEEN=frozenset(way+word for way in ("","さん","ちゃん","くん","さま") for word in "と や も か の は が を に へ で とか から まで より って には にも では でも へは への との からの までの とも".split())
class Rules:
    """What the dictionary does with a text. Made anew when the file has changed."""
    def __init__(self,lines=()):
        rows,self.bad=entries(lines)
        self.count=len(rows)
        self.changed=None       # how many places of the last finished text were changed
        self.trouble=""
        self.alone={}           # said and nothing else: (what is written then, whether it is a short phrase)
        self.keys={}            # letters: [(kind of the letters, reading, what is written), ...]
        self.lookup=[]          # for the sound: (what is written, how it is said, only alone)
        self.verbs=[]           # 写真を取, 写真を撮: a verb with the word before it, in any form
        spoken=[];alike={}
        for row in sorted(rows,key=lambda row:row.lines[0]):
            for reading in row.readings:
                key=fold(reading)
                one=len(reading)==1 and bool(_KANJI.match(reading))
                said=_said(reading) if _KANJI.search(reading) else sound(key)
                # Of two short phrases with one reading the lower line counts. So it did before.
                # Beside a name line, an "exact" line helps where the letters alone are not enough: 冬 for 冬子
                front=0 if row.alone else len(os.path.commonprefix([reading,row.written]))
                if front>1 and re.search("(?:[がをにではへとも一-龯々ァ-ヺーA-Za-z]|から|まで)$",reading[:front]):
                    one,two=(re.fullmatch("([一-龯々])([ぁ-ゖ]{1,14}|[ぁ-ゖ]{0,2}(?:始|続|終|直|忘|過)[ぁ-ゖ]{1,5})",word[front:]) for word in (reading,row.written))
                    same=len(os.path.commonprefix([one[2][::-1],two[2][::-1]])) if one and two else 0
                    p,q=(len(m[2])-same for m in (one,two)) if same else (2,2)          # 道が|分か|れる, 道が|別|れる
                    end=max(p,q)<2 and _forms(one[2][p:],*((one[1],two[1]) if p==q else ()))
                    if end:self.verbs.append((reading[:front+1+p],row.written[:front+1+q],end))
                if row.alone or key in row.single and (len(key)==1 or reading in COMMON):
                    self.alone[_NOT_SAID.sub("",key)]=(row.written,row.alone)
                    if len(said)>1:alike[_NOT_SAID.sub("",said)]=(row.written,row.alone)
                if not row.alone and (len(key)>1 or _KANJI.match(key)):self.add(key,reading,row.written)
                elif row.alone and one and nameable(row.written):self.keys.setdefault(key,[]).append((_ONE_SIGN,reading,row.written))
                if len(said)<2 or not re.fullmatch("[ァ-ヺー]+|[a-z0-9]+",said):continue
                kana=key if not _KANJI.search(key) else said
                small=row.written.lower()
                for way,shown in dict.fromkeys(((said,kana),(plain_b(said),plain_b(kana)))):
                    self.lookup.append((row.written,way,row.alone and not one))
                    spoken.append((hiragana(shown),shown,abbreviated(shown),small.replace(" ",""),small))
            if not row.alone and len(row.written)<=24:
                # luiz and ＬＵＩＺ are Luiz as well. And a name that is there already is a neighbour for others.
                key=flat(row.written)[0]
                for k in {key,re.sub("(?<=[一-龯々])[ヶケガ](?=[一-龯々])","ガ",key)} if key else ():self.keys.setdefault(k,[]).append((_WRITTEN,row.written,row.written))
        for said,what in alike.items():self.alone.setdefault(said,what)
        for words in self.keys.values():words.sort(key=lambda word:word[0])
        self.said={}
        for written,said,alone in self.lookup:
            if not alone:self.said.setdefault(said,written)
        self.longest=max(map(len,self.said),default=0)
        self.spoken=tuple(spoken)

    def add(self,key,reading,written):
        """A way to say a word, with the forms in which the recogniser writes it."""
        for k in dict.fromkeys((key,sound(key),abbreviated(key),plain_b(key),sound(plain_b(key)))):
            self.keys.setdefault(k,[]).append((_READING if k==key else _SAID_SO,reading,written))
            if len(k)>4 and re.fullmatch("[ァ-ヺー]+",k):         # アンチグラビティ, アンチグラビティー
                if k[-1]=="ー":self.keys.setdefault(k[:-1],[]).append((_SAID_SO,reading,written))
                else:self.keys.setdefault(k+"ー",[]).append((_LONGER_END,reading,written))

    def __call__(self,heard,final=True):
        """The text as it is to be written. While more is being said, only the words are looked at.
        Whatever goes wrong here, what was said is kept."""
        text=str(heard)
        try:
            written,changed=self.apply(text,getattr(heard,"hits",None) or (),final)
            trouble="直近の文では、音で確かめられませんでした。" if getattr(heard,"failed",False) else ""
        except Exception:
            written,changed,trouble=text,0,"直近の文では、言葉の変換ができませんでした。"
        if final:self.changed,self.trouble=changed,trouble
        return written

    def pieces(self,text):
        """What is written for a text that somebody types, as [(a part of it, is it from the dictionary)]"""
        try:
            return self.parts(text,(),True)[0]
        except Exception:
            return [(text,False)]

    def apply(self,text,hits,final):
        """-> the text, and how many places were changed"""
        pieces,changed=self.parts(text,hits,final)
        return "".join(piece for piece,_ in pieces),changed

    def parts(self,text,hits,final):
        """-> [(a part of the text, is it from the dictionary)], and how many places were changed"""
        if not self.keys and not self.alone:return [(text,False)],0
        t=Text(text)
        if final:
            written=self.whole(t,hits)
            if written is not None:return [(written,True)],1
        out=[];at=changed=0
        spans,places=self.places(t)
        found=self.listen(t,hits,spans,places)
        if any(x not in places for x in found) and any(not any(a<y and x<b for x,y,_ in found) for a,b,_ in spans):
            # Windows may join a name in kana to the particle before it: the names in kanji, too, tell where the words beside them begin
            spans,more=self.places(t,[x for x in found if x not in places])
            if more!=places:found=self.listen(t,hits,spans,more)
        for a,b,written in found:
            out+=[(text[at:a],False),(written,True)]
            at=b
            changed+=written!=text[a:b] and (b-a>1 or written!=hiragana(text[a:b]))        # ト before a name is no change of a word
        return [*out,(text[at:],False)],changed

    def whole(self,t,hits):
        """What is written for exactly this utterance."""
        if not self.alone:return None
        def found(key):
            what=self.alone.get(_NOT_SAID.sub("",key))
            return what and (what[0] if what[1] else what[0]+re.search("[。！？!?]?$",t.text)[0])          # a word keeps its 。
        written=found(t.key) or found(sound(t.key))
        if written or len(t.text)>60:return written
        letters=[i for i,c in enumerate(t.text) if c.isalnum()]
        if not letters:return None
        written=found(t.said(0,len(t.text)))
        if written:return written
        for gain,number,a,b in hits:
            written,said,alone=self.lookup[number]
            if alone and a<=letters[0] and b>letters[-1] and gain>self.limit(t,letters[0],letters[-1]+1,said)[0]:return written
        return None

    # by the letters

    def places(self,t,others=()):
        """[(begin, end, what is written there)]: where the letters are, and where they are the word.
        others: words that were found in another way"""
        spans={}
        views=dict.fromkeys(((t.key,tuple(t.begin),tuple(t.end)),(sound(t.key),tuple(t.begin),tuple(t.end))))
        if "ヴ" in t.key:       # デヴィン for デビン: one letter less
            found=[(plain_b(m[0]),m.start(),m.end()) for m in re.finditer("ヴ[ァィェォ]?|.",t.key,re.S)]
            views[sound("".join(c for c,_,_ in found)),tuple(t.begin[p] for _,p,_ in found),tuple(t.end[q-1] for _,_,q in found)]=None
        for text,begin,end in views:
            for key,words in self.keys.items():
                p=text.find(key)
                while p>=0:
                    a,b=begin[p],end[p+len(key)-1]
                    q,p=p,text.find(key,p+1)
                    # not inside one sign, ㍍ is five letters
                    if q and begin[q-1]==a or q+len(key)<len(text) and end[q+len(key)]==b:continue
                    # Two words that are said alike: the one whose reading is written just so, or the first one.
                    kind,reading,written=next((w for w in words if w[0]<_WRITTEN and w[1]==t.text[a:b]),words[0])
                    if kind==_LONGER_END and t.text[b-1] not in "ーｰ":continue        # コーデックスうまく: this う is no ー
                    if "・" in t.text[a:b] and len(key)<5 and "・" not in reading:continue         # 結衣・陸
                    if (a,b) not in spans or spans[a,b][1]>kind:spans[a,b]=(written,kind)
        verbs=[x for x in self.forms(t) if x[:2] not in spans]
        if not spans and len(verbs)<2:return [],verbs
        spans=sorted(((a,b,w) for (a,b),(w,kind) in spans.items() if self.means(t,a,b,w,kind)),key=lambda x:(x[0],-x[1]))
        t.begins={a for a,_,_ in spans}
        taken=[]
        def free(span):return not any(span[0]<y and x<span[1] for x,y,_ in (*taken,*others))
        def fits(a,b,written="",beside=()):
            known=[*taken,*beside,*others]
            t.named={y for _,y,_ in known}
            return self.fits(t,a,b,{x for x,_,_ in known},t.named,written)
        begins={}
        for x in spans:begins.setdefault(x[0],[]).append(x)
        count=-1
        while count!=len(taken):        # once more, with the neighbours that were found
            count=len(taken)
            for x in spans:
                if free(x) and fits(*x):taken.append(x)
            if count==len(taken):
                # Windows may take two names and the particle between them for one word. Each of the two tells where the other one ends
                for x,y in ((x,y) for x in spans for n in range(1,7) if t.text[x[1]:x[1]+n] in _BETWEEN for y in begins.get(x[1]+n,())):
                    new=[z for z in (x,y) if z not in taken]
                    if new and all(map(free,new)) and fits(*x,[y]) and fits(*y,[x]):
                        taken+=new
                        break
        # Names side by side have the borders together that none of them has alone: ミオリカ, まおとりこ
        left=[x for x in spans if free(x) and t.text[x[0]:x[1]] not in COMMON and t.text[x[0]:x[1]] not in _KNOWN
              and not {"h","k"}<={script(c) for c in t.text[x[0]:x[1]] if c not in "ーｰ"}]
        for first in left:
            if not free(first):continue
            chain=[first]
            while True:
                end=chain[-1][1]
                more=next((x for x in left if free(x) and (x[0]==end and x[2] not in {y[2] for y in chain} or x[0]==end+1 and t.text[end] in "とや")),None)
                if more is None:break
                chain.append(more)
            while len(chain)>1 and not fits(first[0],chain[-1][1]):chain.pop()
            if len(chain)>1:taken+=chain
        for x in sorted(verbs,key=lambda x:(x[0]-x[1],x[0])):          # 東京駅に|付いた and 駅に|付いた: only the longer one
            if free(x):taken.append(x)
        return spans,sorted(taken)

    def forms(self,t):
        """写真を|取|らない, where 写真を取る was registered for 写真を撮る"""
        found=[]
        for heard,written,end in self.verbs:
            a=t.text.find(heard)
            while a>=0:
                b=a+len(heard)
                if end.match(t.text,b) and t.border(a) and not re.match("初めて(?![いかくもみ、。]|$)",t.text[b-1:]):found.append((a,b,written))          # 仕事を|初めてする
                a=t.text.find(heard,b)
        return found

    def means(self,t,a,b,written,kind):
        """The letters are the word, not only something like it."""
        word=t.text[a:b]
        if kind==_WRITTEN or kind==_SAID_SO and script(word[0])==script(word[-1])=="a":       # codex is Codex. But not in a command, an address or in English: npm install codex
            return word==written or b-a>1 and not (re.search(r"[A-Za-z0-9] $|[-/=#$?&%+~:<>@_.\"'\\]$",t.text[:a]) or re.match(r" [A-Za-z0-9=]|[-/=#$?&%+~:<>@_\"'\\]|\.[A-Za-z0-9]",t.text[b:]))
        if kind==_ONE_SIGN or b-a==1 and _KANJI.match(word) and not fewer_kanji(word,written) and not (nameable(word) and word not in _NAMELIKE):
            return t.person(a,b) and t.text[a-1:a] not in ("お","御")         # お隣さん
        # えー, そー and おお are heard all day, and seldom for 瑛, 颯 and 旺.
        return not kind or len(re.sub("[ァィゥェォャュョヮ]","",t.said(a,b)))>2 or t.person(a,b)

    def fits(self,t,a,b,starts,ends,written=""):
        """What is around the letters a to b is not a part of the word, and the word is meant."""
        text=t.text
        word=text[a:b]
        kinds={script(c) for c in word if c not in "ーｰ"}-{"-"}
        if t.unlike(a,b,written):return False
        if t.respelt(a,b,written):return (t.text[a:b]=="いまだ" or not t.idiom(a,b)) and not t.joined(a,b)         # not in 帰宅時
        if spelt(word,written) and t.told:return False
        if not kinds or {"h","k"}<=kinds and len(word)<4 and not (re.fullmatch("お[ァ-ヺー]{2}",word) and t.border(a) and not re.match("[ァ-ヺー]",text[b:])):return False          # おパス for Opus
        # mc p for MCP. But no "a i" in an English sentence.
        if kinds<={"a","d"} and " " in word and min(map(len,re.split("[ \u3000]+",word)))<2 and (re.search("[A-Za-z0-9] ?$",text[:a]) or re.match(" ?[A-Za-z0-9]",text[b:])):return False
        first,last=script(word[0]),script(word.rstrip("ーｰ")[-1])
        left=script(text[a-1]) if a else "-"
        right=script(text[b]) if b<len(text) else "-"
        if a not in ends:
            if first==left=="k":return False
            if first in "ad" and left in "ad":return False
            if first=="h" and left in "hc" and not any(a-n in ends and text[a-n:a] in _BETWEEN for n in range(1,7)) and not t.before_hiragana(a,b,ends):return False
            if first=="c" and (left=="d" or left=="c" and not t.border(a) and not (nameable(word) and _SINCE.search(text[:a]))):return False         # 今日|日和, that can be 今日日|和 for Windows
        if b not in starts:
            if last in "ad" and (right=="a" or last==right=="d"):return False
            if last=="h" and right in "hc" and not any(b+n in starts and text[b:b+n] in _BETWEEN for n in range(1,7)) and not t.behind_hiragana(a,b) and not (
                len(word)>2 and word[-1]==written[-1]=="く" and _KANJI.match(written) and t.border(a) and (t.border(b) or re.match("な[いるっりられ]",text[b:]))):return False          # おそく|なった
            if last=="k" and right=="c" and _JOINED.match(text,b) and not _WITH.match(text,b):return False
            if last==right=="k" and (len(word)<4 or not t.compound(a,b)):return False
            if first==last=="h" and word in _VERBS and right in "ck" and not (_WITH.match(text,b) or _SUITS.match(text,b)):return False        # めぐる季節
            if last=="c" and right=="c" and not (t.border(b) or _WITH.match(text,b)):return False
            if last=="c" and right=="h" and len(word)==1 and (not (t.endings(b) or _START.match(text,b)) or t.inside(a,b,written)):return False    # 彩る
        if t.idiom(a,b) or t.joined(a,b):return False
        if first==last=="h" and t.by_chance(a,b):return False
        if "を" in word and len(word)<4:return False            # を|カレント is no オカ
        if last in "ad" and re.match(r"_|[.@\\][A-Za-z0-9]",text[b:]) or first in "ad" and re.search(r"_$|[A-Za-z0-9][.@\\]$",text[:a]):return False     # codex.exe
        if word=="ことは" and re.search("[たのなるいうくすつぬむぐぶ]$",text[:a]):return False           # 困ったことは
        if word=="かよ" and script(text[a-1:a] or "-") not in "-" and re.match(r"$|[。、,.!?！？\s]",text[b:]):return False      # また雨かよ。
        # What is registered in kanji is meant so, 日向 for 陽向. One kanji is an everyday word: 気 for 希
        if (word in COMMON or word in _KNOWN or word in _ONE) and (len(word)==1 or not _KANJI.search(word)) and not t.person(a,b):
            if word not in ("なお","そう","こう","かい","かな"):return False
            if text[b:b+1] not in tuple("がをへ") and not (word=="かな" and left=="-"):return False
        # But not where it can only be the word: 青い空, 今日行く, 朝日新聞, 静かな部屋
        if _FORMS.fullmatch(word) and _FORMS.fullmatch(written):return t.border(a) and t.border(b) and not t.stem(a)          # 治す for 直す, but not in やり直す
        if len(word)>1 and first=="c" and last in "hc" and not t.person(a,b):
            if (word in _BEFORE and (len(written)<2 or nameable(written)) or _FORMS.fullmatch(word) and word!="結い") and not fewer_kanji(word,written):return False          # 意外 for 以外, not 京 for 今日
            if (word in COMMON or word in _KNOWN or last=="h" and (len(_KANJI.findall(word))<2 or nameable(written)) and any((a,b)==(x,y) for x,y,_ in t.words)) and (          # 望み, but not 張り付け for 貼り付け
                right=="k" or right=="c" and not _WITH.match(text,b) or last=="h" and re.match("な[^らのんど]|に[^はもつ聞頼お伝]",text[b:])):return False
        return True

    def runs(self,t,places,spans):
        """Letters in katakana that are names and what goes with them, all in one: ミオリカルイス"""
        out=list(places)
        for m in re.finditer("[ァ-ヺーｦ-ﾟ]{3,}",t.text):
            at,before=m.start(),False
            for x,y,_ in [*sorted(p for p in out if p[0]<m.end() and m.start()<p[1]),(m.end(),m.end(),"")]:
                if x-at>(1 if before or x<m.end() else 2):out+=self.run(t,at,x,before,x<m.end() or any(a==x for a,_,_ in out),spans)
                at,before=max(at,y),True
        return sorted(out)

    def run(self,t,s,e,before,behind,spans):
        """One piece of katakana. before, behind: a name is there already"""
        names={}
        for x,y,w in spans:
            if s<=x and y<=e:names.setdefault(x,[]).append((y,w))
        known={}
        def follow(p,named=None):
            """[(begin, end, written)] that covers the rest, None: something else is in it"""
            if p==e:return [] if named else None
            if (p,named) not in known:
                known[p,named]=None
                for y,w in sorted(names.get(p,()),reverse=True):
                    rest=follow(y,w) if w!=named else None          # not リンリン
                    if rest is not None:
                        known[p,named]=[(p,y,w),*rest]
                        break
                else:
                    letter=flat(t.text[p])[0]
                    if named and (letter in tuple("ガハモヲニノヨネカヤデ") or letter=="ト" and (p+1 in names or p+1==e and behind)):
                        rest=follow(p+1," ")
                        if rest is not None:known[p,named]=[(p,p+1,hiragana(t.text[p])),*rest]
            return known[p,named]
        whole=flat(t.text[s:e])[0].startswith(tuple(_WHOLE))
        # ネリン、 is said to somebody. In ネリンが it is another name.
        alone=(s==0 or script(t.text[s-1])=="-") and not re.match(r"[^、。！？!?\s]",t.text[e:])
        for p in [s] if before else [s,*(p for p in range(e-1,s,-1) if not whole and (p-s>1 or alone) and flat(t.text[s:p])[0] in _CALLS)]:
            found=follow(p," " if before else None)
            if found and not any(t.idiom(x,y) for x,y,_ in found):break
        else:return [] if whole else self.goes_on(t,s,e,names.get(s,()))
        words=[x for x in found if x[1]-x[0]>1]
        end=found[-1][2] if found[-1][1]-found[-1][0]==1 else ""
        if len(words)==1 and words[0][1]-words[0][0]==2 and not before and not behind:         # two letters are little
            if p-s==1 and s or _LONGER.match(t.text,s) or end in tuple("のよねかや") and not (end=="の" and re.match(_THEIRS,t.text[e:])):return []
            if whole or end and end in "がはもを" and t.text[e:e+1] in tuple("をがはにのもとでへ"):return []         # マリモを, オメガの
        return found

    @staticmethod
    def goes_on(t,s,e,names):
        """A name and the next words in one: ミオイマイル, ルイスジャール(まいし), レンナ(のに)"""
        rest=hiragana(t.text)
        if len(rest)!=len(t.text) or _LONGER.match(rest,s):return []
        def words(p):return p==e or any(p+n<=e and rest[p:p+n] in _GOES and words(p+n) for n in range(2,8)) and (p-s>3 or rest[p:e] not in _LIKE_ENDS)
        for y,w in sorted(names,reverse=True):
            if y-s>1 and (e-y==1 and _SPLIT.match(rest,y) or e-y>1 and (words(y) or y-s>3 and any(rest[y:y+n] in _GOES for n in range(2,8)))):return [(s,y,w)]
        return []

    @staticmethod
    def called(text,a):
        """A call was written in one with the name: ネーユイ"""
        s=a
        while s and script(text[s-1])=="k":s-=1
        return a-s>1 and flat(text[s:a])[0] in _CALLS and not flat(text[s:a+12])[0].startswith(tuple(_WHOLE))

    # by the sound

    def limit(self,t,a,b,said):
        """-> the gain that is needed, how many letters were heard differently"""
        heard=t.text[a:b]
        off=t.off(said,a,b)
        size=min(max(len(said),2),4)-2
        if t.idiom(a,b) or t.joined(a,b):return 0,off
        across=heard[0] in "はがをにでともへのや" and bool(_KANJI.match(t.text,a+1)) and a>0 and b-a>1 and t.border(a+1)      # 私|も森|さん
        if off==0:
            if heard in COMMON or self.phrase(t,a,b):return _NAMES if t.person(a,b) else _EVERYDAY,0
            need=_JAPANESE if across else (_SAME if t.border(a) and t.border(b) else _CUT)[size]
            return max(need,_KANJI_SAME) if re.fullmatch("[一-龯々]+",heard) and not t.person(a,b) else need,0
        kind=_MEANT if _PERSON.match(t.text,b) else _SIGNS if _KANJI.search(heard) or script(heard[-1])=="a" else _KANA
        need=kind[min(off,2)][size]
        if across or self.phrase(t,a,b) or _KANJI.search(heard) and said in t.said(a,b):need=max(need,_JAPANESE)
        if off>=len(said):
            pieces=all(_KANJI.match(c) for c in heard) and (t.person(a,b) or len(heard)>1 and all(t.border(p) for p in range(a,b+1)))
            need=max(need,_PIECES if pieces else _OTHER)
        if heard in _KNOWN:need=max(need,_ORDINARY)
        if flat(heard)[0] in _THINGS and not t.person(a,b):need=max(need,_JAPANESE)          # クロック for グロック
        return need,off

    @staticmethod
    def phrase(t,a,b):
        """Kanji and kana that are Japanese as they stand: 舞い, 朝日な(ので), 三つ|気(になる)"""
        if re.search("[一-龯々][のがつ][一-龯々]",t.text[a:b]) or re.search(r"[一-龯々\d][ぁ-ゖ]+[一-龯々]",t.text[a:b]) and any(a<x<b for x,_,_ in t.words):return True
        m=re.fullmatch("([一-龯々]+)([ぁ-ゖ]{1,2})",t.text[a:b])
        if not m:return False
        cut=a+len(m[1])
        if any(x<=a and b<=y for x,y,_ in t.words) or not t.border(cut) and not t.border(b-1):return True
        particle=m[2][-1]
        if re.fullmatch("[くえいっしれめけせべげきちりみびん][てただで]",m[2]):return True         # 速くて, 変えた, 読んで
        if particle not in _PARTICLE:return len(m[2])==1
        return bool(re.match(_PARTICLE[particle],t.text[b:]))

    def listen(self,t,hits,spans,places):
        """The places by the letters, and those where the sound tells of a word."""
        text=t.text
        near={};glued=[];particles={}
        for gain,number,a,b in sorted(hits,reverse=True):
            written,said,alone=self.lookup[number]
            if alone:continue
            while a<b and not text[a].isalnum():a+=1
            while a<b and not (text[b-1].isalnum() or text[b-1] in "ーｰ"):b-=1
            key=flat(text[a:b])[0]
            if not key or re.search(r"[^\w ー・]" if len(said)>4 else r"[^\w ー]",text[a:b]):continue
            if said in key or said in sound(key) or flat(written)[0] in key:       # the letters have decided
                glued.append((gain,number,a,b))
                continue
            for found in near.setdefault(number,[]):
                if a<found[2] and found[1]<b:
                    found[3],found[4]=min(found[3],a),max(found[4],b)
                    break
            else:near[number].append([gain,a,b,a,b])
        good=[];inside=[]
        ends={y for _,y,_ in places}
        # The letters are there, and the rules for them refused: a particle in katakana before the name, or クレは for くれは.
        for gain,number,a,b in glued:
            written,said,_=self.lookup[number]
            kinds={script(c) for c in text[a:b] if c not in "ーｰ"}
            if gain>-6.5 and kinds=={"k"} and a and script(text[a-1])!="k" and flat(text[a])[0] in tuple("ハトモガニノワ") and sound(flat(text[a+1:b])[0])==said and \
                    script(text[b:b+1] or "-")!="k":
                good.append((gain+12+2*len(said),0,a+1,b,written))
                particles[a]=hiragana(text[a]) if flat(text[a])[0]!="ワ" else "は"
            elif gain>-4 and kinds=={"h","k"} and sound(flat(text[a:b])[0])==said and t.border(a) and t.border(b):good.append((gain+4+2*len(said),0,a,b,written))
        for number,places_of in near.items():
            written,said,_=self.lookup[number]
            for gain,a,b,low,high in places_of:
                a,b=self.nearest(t,a,b,low,high,said)
                if said in sound(flat(text[a:b])[0]):continue
                if t.unlike(a,b,written) or fewer_kanji(text[a:b],written) and not nameable(text[a:b]) and respelt(text[a:b],written) and not t.respelt(a,b,written):continue          # 方 in やり方 for かた
                need,off=self.limit(t,a,b,said)
                if gain<=need:continue
                odd=re.fullmatch("[一-龯々]+([ぁ-ゖ])",text[a:b]) and off==0       # 美さの案 is no Japanese, 美咲の案 is
                if self.apart(t,a,b,ends,off==0 and gain>-3 and (len(said)>3 or bool(odd)) or bool(_HONOR.match(text,b)) and not _KIN.match(text,max(0,b-2))):good.append((gain-need+2*len(said),off,a,b,written))
                elif script(text[a])==script(text[b-1])=="k":inside.append((a,b,written))
        same=self.same(t)
        good+=[(2*len(written),0,a,b,written) for a,b,written in same if t.person(a,b) or t.name_in_kanji(a,b,written)]
        out=list(places)
        for _,off,a,b,written in sorted(good,reverse=True):
            over=[x for x in out if a<x[1] and x[0]<b]
            # 舞りん is まいりん as a whole, although りん is a word as well.
            if not over or (off==0 or off==1 and len(written)>1 and b-a>1) and all(x in places and a<=x[0] and x[1]<=b and x[1]-x[0]<b-a for x in over):
                out=[x for x in out if x not in over]+[(a,b,written)]
        # 陸 is the name in 陸とみおで and 陸や天音にも, because the other one is a name.
        for a,b,written in same:
            m=re.compile("とか|と|や|・").match(text,b)
            behind=text[a:b] in _NAMELIKE and any(text[y:a] in ("とか","と","や","・") for _,y,_ in out)       # 結衣と陸. But 結衣と海 goes to the sea
            if (behind or m and any(x==m.end() for x,_,_ in out)) and not any(a<y and x<b for x,y,_ in out) and not t.idiom(a,b):out.append((a,b,written))
        out+=[(p,p+1,w) for p,w in particles.items() if any(x==p+1 for x,_,_ in out) and not any(x<=p<y for x,y,_ in out)]
        return self.runs(t,out,spans+inside)

    def same(self,t):
        """[(begin, end, what would be written)]: words in kanji that are said like a name"""
        found=[];words=t.words
        for i,(a,_,_) in enumerate(words):
            said=""
            for _,b,part in words[i:i+3]:
                said+=part
                if len(said)>self.longest:break
                written=self.said.get(sound(flat(said)[0])) if _KANJI.search(t.text[a:b]) else None
                if not written and 1<b-a<4 and all(c in _IN_NAMES for c in t.text[a:b]):          # 舞輪 for まいりん
                    written=next((self.said[k] for k in map(lambda way:sound(flat(way)[0]),name_readings(t.text[a:b])) if len(k)>3 and k in self.said),None)
                if b-a==1 and t.text[a-1:a] in ("お","御"):continue         # お隣さん
                if written and not t.phrased(a,b) and self.apart(t,a,b,(),False) and not t.joined(a,b):found.append((a,b,written))
        # 舞りん|さん for 舞鈴: Windows takes りんさん for one word.
        for m in re.finditer("(?<![一-龯々])([一-龯々]{1,2})[ぁ-ゖー]{1,3}?(?=(さん|ちゃん|くん|さま))",t.text):
            a,b=m.span()
            if not t.border(b+len(m[2])) or not all(c in _NAMING for c in m[1]) or any((a,b)==x[:2] for x in found):continue
            written=next((self.said[k] for k in map(lambda way:sound(flat(way)[0]),name_readings(m[0])) if len(k)>2 and k in self.said),None)
            if written:found.append((a,b,written))
        return found

    def nearest(self,t,a,b,low,high,said):
        """The recogniser writes a name and a particle in one: 名に for メイに. Which words are the name?"""
        low=min((x for x,y,_ in t.words if x<=low<y),default=low)
        high=max((y for x,y,_ in t.words if x<high<=y),default=high)
        edges=sorted({p for word in t.words for p in word[:2] if low<=p<=high}|{a,b})
        whole=lambda x,y:(x and script(t.text[x-1])==script(t.text[x])=="k")+(y<len(t.text) and script(t.text[y-1])==script(t.text[y])=="k")     # not クローダ in クローダウ
        return min((t.off(said,x,y)+1.5*whole(x,y),abs(x-a)+abs(y-b),x,y) for x in edges for y in edges if x<y and x<b and a<y
                   and t.text[x:y].strip(" \u3000")==t.text[x:y] and not re.search(r"[^\w ー・]" if len(said)>4 else r"[^\w ー]",t.text[x:y]))[2:]

    def apart(self,t,a,b,ends,sure):
        """Something else is written from a to b. Is that a part of its own?"""
        text=t.text
        first,last=script(text[a]),script(text[b-1])
        left=script(text[a-1]) if a else "-"
        right=script(text[b]) if b<len(text) else "-"
        if left!="-":
            if first=="c" and left=="d" or first in "ad" and left in "ad":return False
            if first==left=="k":
                if not (b-a>3 and t.border(a)) and not self.called(text,a):return False
            elif not sure and not t.border(a) and not (first=="h" and t.before_hiragana(a,b,ends)):return False
        if right!="-":
            cut=t.around(b)
            if last in "ad" and right in "ad" or last==right=="k" or not sure and cut and not (cut[0]>a and t.endings(b) and t.only_endings(b,cut[1])):return False       # 剣|ぼうの
            if last=="c" and right=="h" and not t.fresh(b):return False         # 登る
            if right=="c" and not _WITH.match(text,b):
                if _JOINED.match(text,b):return False
        return True


# ---- the dictionary: its file ----
#
# terms.tsv has one line for a word: kind TAB what is written TAB how it is said, more ways with | between them.
#   name, term       written wherever it is said
#   exact, shortcut  written when nothing else is said
# A line that cannot be read is left out, and stays in the file as it is. So does every line that is not changed.

DICTIONARY_LIMIT=65536
KINDS=("name","term","exact","shortcut")

class Refused(Exception):
    """Nothing was written. The text tells the user why."""

class Changed(Exception):
    """The file is another one than the change was made for."""

class Entry:
    """One row of the list: a word with all the ways to say it, from one line or several."""
    def __init__(self,written,alone):
        self.written,self.alone,self.readings,self.lines=written,alone,[],[]
        self.single=set()       # readings from an "exact" line

@functools.lru_cache(5000)
def fold(reading):
    """A reading without what makes no difference: the kind of kana, width, case, blanks."""
    return re.sub(r"[\s・]+","",flat(reading)[0])

def split_lines(raw):
    return re.findall(r"[^\n]*\n|[^\n]+",raw.decode("utf-8-sig")) if raw else []

@functools.lru_cache(500)
def pieces(reading):
    """「まいりん、まい」 was typed into the version before as one reading. They are two. 「まい、りん」 is one word with a pause in it."""
    parts=[part.strip() for part in re.split("[、,，/／]",reading) if part.strip()]
    if len(parts)<2 or len({fold(part) for part in parts})<len(parts) or any(len(fold(part))<2 for part in parts):return [reading]
    from difflib import SequenceMatcher
    first,*others=(fold(reading_of(part) or part) for part in parts)
    alike=lambda x:x[0]==first[0] or x in first or first in x or SequenceMatcher(None,x,first).ratio()>=0.5
    return parts if all(map(alike,others)) else [reading]

def fields(line):
    """(kind, written, readings). None: a comment or an empty line. False: it cannot be read."""
    row=_fields(line)
    return row and (row[0],row[1],list(row[2]))

@functools.lru_cache(5000)
def _fields(line):
    if not line.strip() or line.lstrip().startswith("#"):return None
    parts=[x.strip() for x in line.split("\t")]
    if len(parts)!=3 or parts[0] not in KINDS or not parts[1]:return False
    short=parts[0] in ("name","term") or len(parts[1])<=12 and not re.search(r"[。、！？!?\s]",parts[1])       # not in what is written for a whole phrase
    readings=[piece for r in parts[2].split("|") if fold(r) for piece in (pieces(r.strip()) if short else [r.strip()])]
    return (parts[0],parts[1],readings) if readings else False

def entries(lines):
    """-> the rows, words before short phrases, and the numbers of the lines that cannot be read."""
    found,bad,rows=[],[],{}
    for n,line in enumerate(lines):
        row=fields(line)
        if row is False:bad.append(n+1)
        elif row:found.append((n,*row))
    # The version before wrote "exact" beside "name" for one and the same correction. That is one row.
    words={written for _,kind,written,_ in found if kind in ("name","term")}
    for n,kind,written,readings in found:
        alone=kind=="shortcut" or kind=="exact" and written not in words
        entry=rows.setdefault((written,alone),Entry(written,alone))
        entry.lines.append(n)
        for reading in readings:        # るいす says nothing that ルイス has not said
            if fold(reading) not in map(fold,entry.readings):entry.readings.append(reading)
            if kind=="exact":entry.single.add(fold(reading))
    return sorted(rows.values(),key=lambda entry:entry.alone),bad

def line_end(line):
    return line[len(line.rstrip("\r\n")):]

def file_end(lines):
    return "\r\n" if any(line.endswith("\r\n") for line in lines) else "\n"

def line_for(kind,written,readings,end):
    return "\t".join((kind,written,"|".join(readings)))+end

def kind_for(readings,alone):
    # Nobody is asked for the kind. The versions before treat a long word better as "term".
    return "shortcut" if alone else "term" if min(map(len,readings))>=4 else "name"

def same_row(lines,written,alone):
    return next((e for e in entries(lines)[0] if (e.written,e.alone)==(written,alone)),None)

def owners(lines,reading,alone):
    """The rows that have this reading, the one that counts first. Of two short phrases that is the lower one."""
    rows=[e for e in entries(lines)[0] if e.alone==alone and fold(reading) in map(fold,e.readings)]
    return rows[::-1] if alone else rows

def others(lines,reading,written,alone):
    """The rows that would write something else for this reading. A long text for the name alone may stay beside the name."""
    return [e for e in owners(lines,reading,alone)+([] if alone else [e for e in owners(lines,reading,True) if wordlike(e)]) if e.written!=written]

def without(lines,entry,gone):
    """The lines after some readings of a row were taken away. A line that has none left goes."""
    gone=set(map(fold,gone))
    out=[]
    for n,line in enumerate(lines):
        if n in entry.lines:
            kind,written,readings=fields(line)
            left=[r for r in readings if fold(r) not in gone]
            if not left:continue
            if left!=readings:line=line_for(kind,written,left,line_end(line))
        out.append(line)
    if not entry.alone and same_row(out,entry.written,False) is None:
        # Only "exact" lines are left. They would be a short phrase from now on, and 朱里 is no longer written in a sentence.
        for n,line in reversed(list(enumerate(out))):
            row=fields(line)
            if row and row[:2]==("exact",entry.written) and any(len(fold(r))>1 for r in row[2]):
                out[n:n+1]=new_lines("name",entry.written,row[2],False,line_end(line) or file_end(out))
    return out

def as_typed(lines,entry,readings):
    """みお instead of ミオ makes no difference, but the list shows what the user has typed."""
    typed={fold(r):r for r in readings}
    out=list(lines)
    for n in entry.lines:
        kind,written,old=fields(lines[n])
        new=[typed.get(fold(r),r) for r in old]
        if new!=old:out[n]=line_for(kind,written,new,line_end(lines[n]))
    return out

def new_lines(kind,written,readings,alone,end):
    """The lines for a new row. One letter is written only where it is said alone: in a name line the versions before put it into 気になる."""
    short=[] if alone else [r for r in readings if len(fold(r))<2]
    long=[r for r in readings if r not in short]
    return ([line_for("name" if kind=="name" else kind_for(long,alone),written,long,end)] if long else [])+([line_for("exact",written,short,end)] if short else [])

def add_word(lines,readings,written,alone,kind=None,at=None):
    """The lines with this word. A reading that another word had goes to this one. at: where a new row begins"""
    for reading in readings:
        for entry in others(lines,reading,written,alone):
            row=same_row(lines,entry.written,entry.alone)
            lines=without(lines,row,[reading])
            left=None if alone or row.alone or same_row(lines,row.written,False) else same_row(lines,row.written,True)
            more=[r for r in left.readings if r in row.readings and len(r)==1 and _KANJI.match(r)] if left else []
            if more:lines,readings=without(lines,left,more),[*readings,*(r for r in more if r not in readings)]          # 隣 was learnt for 鈴, and goes with りん to 倫
    for entry in [] if alone else owners(lines,written,False):          # 舞里 was learnt for 舞鈴, and is a word of its own now. So is ください after 下さい
        if entry.written!=written and (entry.written in readings or _KANJI.search(written)):lines=without(lines,same_row(lines,entry.written,False),[written])
    short=None if alone else same_row(lines,written,True)
    if short and set(map(fold,short.readings))<=set(map(fold,readings)):       # as a word it says more than as a short phrase
        lines=[line for n,line in enumerate(lines) if n not in short.lines or fields(line)[0]!="shortcut"]
    entry=same_row(lines,written,alone)
    new=[r for r in readings if not entry or fold(r) not in map(fold,entry.readings)]
    there=same_row(lines,written,True) if not entry and not alone else None          # exact 鈴 り: one letter stays in its line
    new=[r for r in new if not there or len(fold(r))>1 or fold(r) not in map(fold,there.readings)]
    if not new:return lines
    lines=list(lines)
    if entry:
        n=next((n for n in entry.lines if fields(lines[n])[0]!="exact"),None)
        if n is not None and all(len(fold(r))>1 for r in new) or alone:
            n=entry.lines[0] if n is None else n
            old_kind,_,old=fields(lines[n])
            # The version before puts every "term" in the middle of other words, りん in りんご.
            lines[n]=line_for("name" if old_kind=="term" and min(map(len,new))<4 else old_kind,written,old+new,line_end(lines[n]))
            return lines
        at=entry.lines[-1]+1
    end=file_end(lines)
    if lines and not line_end(lines[-1]):lines[-1]+=end
    at=len(lines) if at is None else min(at,len(lines))
    return lines[:at]+new_lines(kind,written,new,alone,end)+lines[at:]

def change_word(lines,old,readings,written,alone,seen=None):
    """A row gets other content and stays at its place. old: (written, alone) of the row
    seen: the readings that the user had before the eyes. One that was added since then stays."""
    entry=same_row(lines,*old)
    if entry is None:raise Changed
    lines=as_typed(lines,entry,readings)
    if seen is not None:
        known=set(map(fold,[*seen,*readings]))
        readings=[*readings,*(r for r in entry.readings if fold(r) not in known)]
    if (written,alone)==tuple(old):
        keep=set(map(fold,readings))
        return add_word(without(lines,entry,[r for r in entry.readings if fold(r) not in keep]),readings,written,alone,at=entry.lines[0])
    if alone==entry.alone and set(map(fold,readings))==set(map(fold,entry.readings)) and same_row(lines,written,alone) is None:
        # Only the spelling: every line keeps its kind.
        # An "exact" line beside a word counts in every sentence.
        kind=lambda line:"shortcut" if alone and same_row(lines,written,False) else fields(line)[0]
        lines=[line_for(kind(line),written,fields(line)[2],line_end(line)) if n in entry.lines else line for n,line in enumerate(lines)]
        return add_word(lines,readings,written,alone)
    kind=next((k for k in (fields(lines[n])[0] for n in entry.lines) if k!="exact"),None) if alone==entry.alone else None
    return add_word([line for n,line in enumerate(lines) if n not in entry.lines],readings,written,alone,kind,entry.lines[0])

def remove_word(lines,written,alone):
    entry=same_row(lines,written,alone)
    if entry is None:raise Changed
    return [line for n,line in enumerate(lines) if n not in entry.lines]

def wordlike(entry):
    """A name that was registered as a short phrase. The window before had that preselected."""
    if not entry.alone or len(entry.written)>12 or re.search(r"[。、！？!?@:/\d]|です$|ます$|した$|さい$|[様殿]$|御中$|ありがと|お疲れ|お世話|よろしく|会社|[店部課]$|^[お御]",entry.written):return False
    for reading in entry.readings:
        key=fold(reading)
        # あり for ありがとう and かいしゃ for 株式会社カモメ save letters. A name is as long as it is said.
        if len(key)<2 or _KANJI.search(reading) or hiragana(key) in COMMON or hiragana(key) in _KNOWN:return False
        whole=fold(reading_of(entry.written))
        if len(whole)>len(key) and whole.startswith(key) and whole not in map(fold,entry.readings):return False
    return True

def short_names(rows):
    """The names among the short phrases that are not written in a sentence yet."""
    words={e.written:set(map(fold,e.readings)) for e in rows if not e.alone}
    return [e for e in rows if wordlike(e) and not set(map(fold,e.readings))<=words.get(e.written,set())]

def to_words(lines,chosen):
    """These short phrases become words. One whose reading belongs to another word stays as it is."""
    for entry in reversed(entries(lines)[0]):           # Of two with the same reading the lower one is in use.
        row=same_row(lines,entry.written,True) if entry.alone and entry.written in chosen else None
        if row is None or all(len(fold(r))<2 for r in row.readings) or any(e.written!=row.written for r in row.readings for e in owners(lines,r,False)):continue
        lines=add_word([line for n,line in enumerate(lines) if n not in row.lines],row.readings,row.written,False,at=row.lines[0])
    return lines

def became(chosen,before,now):
    """What became of these short phrases. before: all words until now. now: {(word, is it a short phrase)} -> (the words, what to say, is not all of it good)"""
    left=[w for w in chosen if (w,True) in now]
    words=[w for w in chosen if w not in left and (w,False) in now]
    gone=[w for w in before if not now&{(w,False),(w,True)}]         # two had the same reading, and one of them was never written
    some=lambda all:f"「{shorter(all[0])}」{'など' if len(all)>1 else ''}は、"
    return words,((f"{len(words)}件を、文の中でも使うようにしました。" if words else "")+
                  (some(gone)+"同じ読みのことばがほかにあるので、消しました。" if gone else "")+
                  (some(left)+"読みがほかのことばと同じか1文字なので、そのままです。" if left else "")),bool(left or gone)

def merge(base,mine,now):
    """The change from base to mine, made to the lines there are now. None: a line that it needs has gone."""
    if now==base:return mine
    from difflib import SequenceMatcher
    out=list(now)
    bare=lambda lines:[line.rstrip("\r\n") for line in lines]
    steps=[]
    for tag,a,b,c,d in SequenceMatcher(None,bare(base),bare(mine),autojunk=False).get_opcodes():        # the end of a line alone is no change
        # Line by line, if there are as many as before: somebody may have put another one between them.
        if tag=="replace" and b-a==d-c:steps+=[(a+i,a+i+1,c+i,c+i+1) for i in range(b-a)]
        elif tag!="equal":steps.append((a,b,c,d))
    for a,b,c,d in reversed(steps):
        old=base[a:b]
        if old:
            at=[i for i in range(len(out)) if bare(out[i:i+len(old)])==bare(old)]
            if not at:return None
            at=min(at,key=lambda i:abs(i-a))
        else:       # behind the line that was before it, or at the same place
            at=[i+1 for i,line in enumerate(bare(out)) if a and [line]==bare(base[a-1:a])]
            at=min(at,key=lambda i:abs(i-a)) if at else min(a,len(out))
        out[at:at+len(old)]=mine[c:d]
    end=file_end(now)
    return [line if line_end(line) or i==len(out)-1 else line+end for i,line in enumerate(out)]

def unsaved(exc):
    if getattr(exc,"errno",None)==28 or getattr(exc,"winerror",None) in (39,112):
        return "ディスクに空きがないため、保存できませんでした。"
    if isinstance(exc,PermissionError):
        return "辞書のファイルに書き込めませんでした。ほかのソフトで開いていたら、閉じてください。"
    return "辞書を保存できませんでした。"

class Glossary:
    """The file, and what it says now."""
    UNREADABLE="辞書のファイルを読めません。中身は変えていません。ほかのソフトで開いていたら、閉じてください。"
    ENCODED="辞書のファイル（terms.tsv）の文字の形式が違うため、読めません。メモ帳で開き、「名前を付けて保存」で文字コードを「UTF-8」にして保存し直してください。"
    TOO_LARGE="辞書が64KBを超えています。使わない言葉を消してください。"
    def __init__(self,path):
        self.path=Path(path)
        self.lock=threading.Lock()      # the recogniser reads while the user saves
        self.seen=()                    # when the file was written, and its size
        self.current=Rules()
        self.trouble=""

    def raw(self):
        with self.lock:return self.path.read_bytes() if self.path.is_file() else None

    def lines(self):
        """The lines as they are in the file. Refused: they cannot be read."""
        try:return split_lines(self.raw())
        except OSError:raise Refused(self.UNREADABLE) from None
        except UnicodeError:raise Refused(self.ENCODED) from None

    def rules(self):
        """What the file says now. If it cannot be read, what it said before."""
        try:
            try:at=self.path.stat()
            except FileNotFoundError:seen=(0,0)
            else:seen=(at.st_mtime_ns,at.st_size)
            if seen!=self.seen:
                if seen[1]>DICTIONARY_LIMIT:raise Refused(self.TOO_LARGE)
                self.current,self.seen=Rules(self.lines()),seen
            self.trouble=""
        except Exception as exc:
            self.trouble=(self.TOO_LARGE if str(exc)==self.TOO_LARGE else "辞書のファイルを読めないため、")+("前に読めた内容を使っています。" if self.current.count else "言葉の変換をしていません。")
        return self.current

    def write(self,data,original):
        """A whole new file beside the old one, then the names are exchanged."""
        import tempfile
        if len(data)>DICTIONARY_LIMIT and len(data)>=len(original or b""):raise Refused("登録が多すぎます（辞書は64KBまで）。使わない言葉を消してください。")
        temporary=None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent,prefix=".terms-",delete=False) as out:
                temporary=Path(out.name)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            for wait in (0.05,0.1,0.2,None):
                if self.raw()!=original:raise Changed
                try:
                    with self.lock:
                        # Windows does not rename over a file that somebody else has just made.
                        if original is None:temporary.rename(self.path)
                        else:temporary.replace(self.path)
                    break
                except PermissionError:         # somebody looks at the file just now, a virus scanner for example
                    if wait is None:raise
                    time.sleep(wait)
            temporary=None
        finally:
            for wait in (0.05,0.1,0.2) if temporary is not None else ():
                try:
                    temporary.unlink(missing_ok=True)
                    break
                except OSError:time.sleep(wait)

    def save(self,edit):
        """edit(lines) -> lines. It is made to the newest content, once more if that changes meanwhile.
        -> (the lines before, the lines after) for undo. None: nothing was to be changed"""
        for _ in range(5):
            try:raw=self.raw()
            except OSError:raise Refused(self.UNREADABLE) from None
            try:old=split_lines(raw)
            except UnicodeError:raise Refused(self.ENCODED) from None
            new=edit(old)
            if new is None:raise Changed
            if new==old:return None
            data="".join(new).encode("utf-8")
            if raw and raw.startswith(b"\xef\xbb\xbf"):data=b"\xef\xbb\xbf"+data
            try:self.write(data,raw)
            except (Changed,FileExistsError):continue
            except OSError as exc:raise Refused(unsaved(exc)) from exc
            return old,new
        raise Refused("辞書がほかの所で何度も変わっています。少し待ってから、もう一度お試しください。")

    def undo(self,change):
        """Take back this one change. What has been changed before or since then stays."""
        old,new=change
        return self.save(lambda now:merge(new,old,now))

def data_folder():
    """The files of the user: the dictionary, the settings. An update of the program leaves them alone."""
    return ROOT.parent/"data"

def model_path():
    return ROOT.parent/"model"/MODEL
def voice_path():
    """For listening to one's own voice first. The large zip has it."""
    return ROOT.parent/"voice"/VOICE

class VoiceGate:
    """50 ms audio blocks, short in-memory pre-roll, finalise after a pause."""
    def __init__(self,pause=DEFAULT_PAUSE,pre_roll=PRE_ROLL_BLOCKS,room=False):
        from collections import deque
        self.pre_roll,self.room=pre_roll,room
        self.pause_blocks=round(pause*BLOCKS_PER_SECOND)
        self.pre=deque(maxlen=pre_roll)
        self.pre_context=deque(maxlen=pre_roll)
        self.blocks=[]
        self.context=[]
        self.loud=0
        self.quiet=0
        self.started=False
        self.done=False
        self.lead=0             # so many blocks at the beginning are for the comparison of voices only
        self.ahead=0            # so many are from long before the first loud sound
        self.floor=0.003
    def feed(self, frames, rms, started_at=None):
        if self.done: return
        voiced=rms>=max(0.008, self.floor*3.1)
        context=(rms,voiced,started_at)
        if not self.started:
            self.pre.append(frames)
            self.pre_context.append(context)
            self.loud=self.loud+1 if voiced else 0
            if not voiced: self.floor=min(0.025, 0.96*self.floor+0.04*rms)
            if self.loud>=3:
                self.started=True
                self.blocks=list(self.pre);self.pre.clear()
                self.context=list(self.pre_context);self.pre_context.clear()
                self.lead=self.silence()
                if not self.room:
                    del self.blocks[:self.lead],self.context[:self.lead]
                    self.lead=0
                self.ahead=max(0,len(self.blocks)-3-LEAD_BLOCKS)
            return
        self.blocks.append(frames)
        self.context.append(context)
        self.quiet=0 if voiced else self.quiet+1
        if self.quiet>=self.pause_blocks or len(self.blocks)>=MAX_CHUNK_SECONDS*BLOCKS_PER_SECOND:
            self.done=True

    def silence(self):
        """So many blocks before the first sound, however soft, are nothing but the room. With 2 s of that the recogniser writes 三時 more often than 3時."""
        loud=[rms for rms,_,_ in self.context]
        room=max(0.0008,1.7*sorted(loud)[len(loud)//10])
        first=next((i for i,rms in enumerate(loud) if rms>room),len(loud)-3)
        return max(0,min(first,len(loud)-3)-LEAD_BLOCKS)

    def continuous_cut(self,since=0):
        """Prefer a quiet neighborhood in the sliding search, not a fixed syllable boundary.
        since: how many blocks ago the last word ended, as the recogniser has told. Beside a video that is not silent."""
        latest=len(self.blocks)-max(self.quiet,min(since,self.pause_blocks+30))-SPLIT_TAIL_BLOCKS
        earliest=max(3,min(SOFT_SPLIT_SECONDS*BLOCKS_PER_SECOND,latest-4*BLOCKS_PER_SECOND))
        if latest<=earliest:return latest
        radius=3
        def score(index):
            neighborhood=self.context[index-radius:index+radius]
            return (sum(meta[1] for meta in neighborhood),
                    max(meta[0] for meta in neighborhood),
                    sum(meta[0] for meta in neighborhood), -index)
        return min(range(earliest,latest+1),key=score)

    def carry(self, start):
        """Continue an already open utterance without requiring another three voiced frames."""
        next_gate=VoiceGate(self.pause_blocks/BLOCKS_PER_SECOND,self.pre_roll,self.room)
        next_gate.started=True
        next_gate.floor=self.floor
        next_gate.blocks=self.blocks[start:]
        next_gate.context=self.context[start:]
        next_gate.ahead=max(0,self.ahead-start)
        for _,voiced,_ in reversed(next_gate.context):
            if voiced:break
            next_gate.quiet+=1
        return next_gate

class Clip(list):
    """started: when the sound began, or the words, as soon as the recogniser has told that. times: when each block began.
    near: the second where the last word ended, as far as that is known already. sure: a draft has found the registered voice in it.
    search: a video goes on, and no draft has found a word of the user in it. found: that draft, if the clip ends the sentence
    paused: the user has stopped speaking then. natural: and it is a whole sentence. ok_at, ok_end: when the OK at its end began,
    and when its last word was over. alone: nothing was said before the OK, and these are its words"""
    def __init__(self, blocks, started, natural, continues=False, near=None, times=(), sure=False, search=False, found=None):
        super().__init__(blocks)
        self.started, self.natural, self.continues, self.near, self.times = started,natural,continues,near,times
        self.sure, self.search, self.found = sure,search,found
        self.lead=0             # so many blocks at the beginning are only the silence of the room
        self.paused, self.ok_at, self.ok_end, self.alone = natural,None,None,None

    def words_from(self, second):
        """An OK counts for the text that stood there when it was said, not when a video began. A little earlier is the safe side."""
        if self.times:self.started=max(self.started,self.time(second-0.5))

    def time(self, second):
        return self.times[min(len(self.times)-1,max(0,int(second*BLOCKS_PER_SECOND)))]


class PhraseAssembly:
    """Model chunks are not user-visible sentence boundaries."""
    def __init__(self):
        self.fragments=[]
        self.started=None

    def append(self,text,clip):
        if text:
            if not self.fragments:self.started=clip.started
            self.fragments.append(text)
        if getattr(clip,"continues",False):return None
        return self.flush()

    def preview(self,draft=""):
        """All of it: this is also what is kept when the program ends suddenly or the text is discarded."""
        return " ".join([*self.fragments,draft]).strip()

    def flush(self):
        words,self.fragments=self.fragments,[]
        started,self.started=self.started,None
        if not words:return None
        allowed=all(isinstance(word,SpokenPhrase) and word.can_cleanup for word in words)
        return SpokenPhrase(" ".join(words),allowed),started


class Draft(str):
    """What has been said until now. quiet: how many seconds ago its last word ended. None: there is no word in it. sure: see Heard"""
    def __new__(cls,text,quiet,sure=True):
        value=super().__new__(cls,text)
        value.quiet,value.sure=quiet,sure
        return value


class RollingVoice:
    def __init__(self,pause=DEFAULT_PAUSE,now=0.0,continuous=False,pre_roll=PRE_ROLL_BLOCKS,room=False):
        from collections import deque
        self.pause=pause
        self.pre_roll,self.room=pre_roll,room          # room: the silence before the first word is wanted as well
        self.gate=VoiceGate(pause,pre_roll,room)
        self.completed=deque()
        self.last_voice=self.last_block=self.started=now
        self.continuous=continuous
        self.closed=False
        self.serial=0
        self.draft_voice_at=None
        self.onset=None
        self.split=False
        self.fault=None
        self.expired=False
        self.cleared=None       # when the last text was discarded
        self.video=False        # nobody was speaking at the last press, and there was sound all the same
        # Counted in blocks since the microphone was opened
        self.fed=0
        self.looked=0           # the end of the last draft
        self.look=0             # its beginning
        self.checked=0          # until here every sound has been in a draft
        self.word_end=None      # of this sentence, as the recogniser heard it
        self.sure=False         # the voice of these words has been compared
        self.mine=False         # the same, for the blocks that are still open
        self.wordless=False     # the sound that goes on now has no words of the user in it
        self.beside=False       # and that has been so before this sentence: a video, music, a machine
        self.hush=0             # so long it had been silent at the end of the last draft
        self.piece=self.found=None      # the last draft, and the last one with the registered voice in it

    def draft(self):
        if self.closed or self.completed or not self.gate.started or len(self.gate.blocks)<DRAFT_MIN_BLOCKS:
            return None
        g,soon,over=self.gate,False,False
        # A short piece of a video cannot be told from the user.
        if self.wordless and len(g.blocks)-g.ahead<WORDLESS_MIN_BLOCKS:return None
        if self.word_end is not None:
            # The look that finds the end of the sentence should not wait for one that comes just too early.
            left=self.word_end+g.pause_blocks+1-self.fed
            soon=0<left<=BLOCKS_PER_SECOND//2
            # The sound of something else may have ended a moment ago. Its own silence takes longer than this look.
            over=left<=0 and self.looked-self.word_end<g.pause_blocks and g.quiet<g.pause_blocks-BLOCKS_PER_SECOND//2
        if soon or self.last_voice==self.draft_voice_at and not over:
            return None
        self.draft_voice_at=self.last_voice
        # Nobody speaks, only a video: half of it is enough to notice the first words, if that leaves no gap.
        size=max(DRAFT_WINDOW_BLOCKS//2,min(DRAFT_WINDOW_BLOCKS,self.fed-self.checked)) if self.wordless else DRAFT_WINDOW_BLOCKS
        blocks=g.blocks[-size:]
        self.looked,self.hush=self.fed,g.quiet
        self.look=self.fed-len(blocks)
        self.piece=self.clip(blocks,False,self.look)
        return self.serial, self.piece

    def clip(self,blocks,natural,first,continues=False,sure=False):
        """first: the number of the first block"""
        near=None if self.word_end is None else (self.word_end-first)/BLOCKS_PER_SECOND
        begin=first-self.fed+len(self.gate.blocks)
        clip=Clip(blocks,self.onset,natural,continues,near,[at for _,_,at in self.gate.context[begin:begin+len(blocks)]],sure,self.wordless,
                  self.found if sure and not continues else None)
        clip.lead=max(0,self.gate.lead-begin)
        return clip

    def heard(self,serial,quiet,sure=True):
        """What the last draft was. quiet, sure: see Draft. A video or music may go on when the user has stopped.
        So the pause is counted from the last word, too. -> whether that was the end of the sentence"""
        if self.closed or serial!=self.serial:return False
        g=self.gate
        first=self.fed-len(g.blocks)
        if self.look<=max(first,self.checked):self.checked=self.looked
        if quiet is not None:
            end=self.looked-round(quiet*BLOCKS_PER_SECOND)
            # The looks into a long pause see less and less of the words. They do not take the place of the one that had more.
            if sure and (not self.mine or quiet<=1.5 or end>(self.word_end or 0)+4):self.found=self.piece
            self.word_end=max(self.word_end or 0,end)
            self.wordless=False
            if sure:self.sure=self.mine=True
        elif not self.sure and (self.word_end is None or self.look<=max(first,self.word_end-BLOCKS_PER_SECOND)):
            # With more of the sound it is clear: the words were of somebody else.
            self.word_end=None
        if self.word_end is None:
            # Nobody has said a word yet: the recogniser need not go through minutes of a video. A moment of it proves nothing.
            if self.looked-max(self.look,first+g.ahead)>=WORDLESS_MIN_BLOCKS:self.wordless=self.beside=True
            old=self.looked-DRAFT_WINDOW_BLOCKS-first
            if self.checked==self.looked and old>0:self.cut(old)
            return False
        begin=self.looked-g.pause_blocks
        if self.word_end>begin:return False
        # What has just begun may be the next word, or a hum before it: the recogniser needs up to a second to hear that.
        # So something else has to have sounded earlier in this pause, or another second and a half have to pass.
        # If it has not been there before the sentence, it has to be longer than a breath or a cough, and go on.
        past=[voiced for _,voiced,_ in g.context[max(0,self.word_end-first):self.looked-first]]
        held=(past+[False]).index(False)        # the end of the word itself
        rest=past[held:-HUM_BLOCKS]
        loud=sum(rest)
        # Also where something did sound before: a chair and a breath are no video.
        if self.beside:other=held>BLOCKS_PER_SECOND or loud>=max(3,min(BLOCKS_PER_SECOND//2,len(rest)//4))
        else:other=self.hush<HUSH_BLOCKS and (held>2*BLOCKS_PER_SECOND or loud>=BLOCKS_PER_SECOND)
        if not (other or self.hush<BLOCKS_PER_SECOND and self.word_end<=begin-LATER_BLOCKS):return False
        # All of the sound is kept, for this sentence or for the next one: a word may just begin.
        if self.hush>=HUSH_BLOCKS and g.quiet>=self.fed-self.looked+self.hush:
            # The video has ended, too. Its last words are no sentence of their own.
            cut=len(g.blocks)-g.quiet+HUSH_BLOCKS
            self.completed.append(self.clip(g.blocks[:cut],not self.split,first,sure=self.mine))
            self.follow(g,cut)
            self.wordless=self.beside=False
        else:
            cut=max(1,begin+min(BLOCKS_PER_SECOND,g.pause_blocks//2)-first)
            self.completed.append(self.clip(g.blocks[:cut],not self.split,first,sure=self.mine))
            self.cut(cut)
            self.wordless=self.beside=True
        self.split=self.sure=self.mine=False
        self.word_end=None
        self.completed[-1].paused=True
        self.serial+=1
        return True

    def cut(self,start):
        self.onset=self.gate.context[start][2]
        self.gate=self.gate.carry(start)

    def follow(self,g,cut):
        """A new sentence may begin. What is left of the one before, from this block on, is its first sound."""
        self.gate=VoiceGate(self.pause,self.pre_roll,self.room)
        self.gate.floor=g.floor
        self.gate.pre.extend(g.blocks[cut:])
        self.gate.pre_context.extend(g.context[cut:])

    def part(self,now):
        """A press ends the sentence here, and the sound goes on. -> how many pieces from before it are still to be written"""
        g=self.gate
        self.video=self.wordless
        if g.started:
            cut=len(g.blocks)-max(0,min(g.quiet-HUSH_BLOCKS,self.pre_roll))
            self.completed.append(self.clip(g.blocks[:cut],False,self.fed-len(g.blocks),sure=self.mine))
            self.follow(g,cut)
            self.word_end=None
            self.wordless=self.beside=self.sure=self.mine=self.split=False
            self.serial+=1
        self.anew(now)
        return len(self.completed)

    def clear(self,now):
        """Nothing of what was said until now is wanted any more, and the sound goes on."""
        self.completed.clear()
        self.follow(self.gate,len(self.gate.blocks))
        self.word_end=None
        self.wordless=self.beside=self.sure=self.mine=self.split=False
        self.serial+=1
        self.cleared=now
        self.anew(now)

    def goes_on(self):
        """Has the next sentence begun after the press? The sound of a video goes on as well: then only words count."""
        return bool(self.completed) or self.gate.started and (self.word_end is not None or not self.video)

    def wait(self,pause):
        """The user has chosen another pause. It counts from now on."""
        self.pause=pause
        self.gate.pause_blocks=round(pause*BLOCKS_PER_SECOND)

    def anew(self,now):
        """Somebody is there: the silence and the hour count from now on."""
        self.started=self.last_voice=now

    def next(self,now):
        """Another microphone goes on where this one has stopped. -> what listens to it. The sentence ends here, and nothing of it is lost."""
        if self.fault:self.closed=False         # a fault leaves out what is still open
        self.finish()
        new=RollingVoice(self.pause,now,self.continuous,self.pre_roll,self.room)
        new.completed,new.serial,new.started,new.last_voice=self.completed,self.serial+1,self.started,self.last_voice
        return new

    def fail(self):
        self.closed=True
        self.serial+=1
        self.fault="音声の一部が抜けたため、聞き取りを止めました。"

    def feed(self,frames,rms,now,block_start=None):
        if self.closed:return
        if self.total_expired(now) or self.idle_expired(now):
            self.expired=True
            self.finish()
            return
        if len(self.completed)>=35:
            self.fail()
            return
        self.last_block=now
        # The driver hands it over late: it is still the sentence that has been discarded.
        if self.cleared is not None and now<self.cleared+0.3 and block_start is not None and block_start+1/BLOCKS_PER_SECOND<=self.cleared:return
        self.fed+=1
        g=self.gate
        if rms>=max(0.008,g.floor*3.1):
            self.last_voice=now
            if not g.started and not g.loud:
                self.onset=now-1/BLOCKS_PER_SECOND if block_start is None else block_start
        start_at=now-1/BLOCKS_PER_SECOND if block_start is None else block_start
        g.feed(frames,rms,start_at)
        if g.done:
            by_pause=g.quiet>=g.pause_blocks
            first=self.fed-len(g.blocks)
            if by_pause:
                # The next word may begin softly at the end of the pause.
                cut=len(g.blocks)-min(TAIL_BLOCKS,g.pause_blocks//3)
                self.completed.append(self.clip(g.blocks[:cut],not self.split,first,sure=self.mine))
                self.completed[-1].paused=True
                self.follow(g,cut)
                self.word_end=None
                self.wordless=self.beside=self.sure=self.mine=False
            else:
                cut=g.continuous_cut(0 if self.word_end is None else self.fed-self.word_end)
                self.completed.append(self.clip(g.blocks[:cut],False,first,True,self.mine))
                self.cut(cut)
                self.mine=False
            self.split=not by_pause
            self.serial+=1

    def idle_expired(self,now):
        return not self.continuous and now-self.last_voice>=IDLE_SECONDS
    def total_expired(self,now):
        # Not inside a sentence, unless that one does not end either.
        over=now-self.started-MAX_SECONDS
        return not self.continuous and (over>=60 or (over>=0 and not self.gate.started))
    def finish(self):
        if not self.closed and self.gate.started and self.gate.blocks:
            self.completed.append(self.clip(self.gate.blocks,False,self.fed-len(self.gate.blocks),sure=self.mine))
        self.closed=True
        self.serial+=1

def capture_block(gate, np, frames, count, flags, now,block_start=None):
    if gate.closed:
        return
    if flags or count != len(frames) or not count or not np.isfinite(frames).all():
        gate.fail()
        return
    gate.feed(frames.copy(),float(np.sqrt(np.mean(frames*frames))),now,block_start)

def finish_review(queued_body, visible, incomplete, waiting):
    """An OK requested during speech can only authorize the original, complete body."""
    return (queued_body is not None and queued_body==visible
            and bool(visible.strip()) and not incomplete and not waiting)
def part_of(clip,rate,first,last):
    """The sound of the words, and a little around it: a video may go on before and after them. At least 2 s"""
    if last is None:return clip
    import numpy as np
    wave=np.concatenate(clip)
    # The recogniser hears a word up to half a second after it has begun.
    first,last=first-0.5,last+0.3
    more=max(0.0,2.1-(last-first))/2
    begin=max(0,min(int((first-more)*rate),len(wave)-int(2.1*rate)))
    return [wave[begin:max(int((last+more)*rate),begin+int(2.1*rate))]]


def decode_clip(engine, clip, rate, provisional, rules, voice=None):
    """rules: what the dictionary does, see Rules"""
    options={} if voice is None else {"voice":voice}
    # The words are looked for in the sound when the sentence is complete.
    if rules.spoken and not provisional:options["words"]=rules.spoken
    decoded=recognize(engine,clip,rate,**options)
    if getattr(decoded,"only_ok",False) and split_ok(decoded)!=("",True):decoded=""
    whole,found=clip,getattr(clip,"found",None)
    if not decoded and found is not None and voice is not None:
        # In all of the sound the recogniser hears only the video. The words stood on the screen already, so they are written.
        clip,found.sure=found,True
        decoded=recognize(engine,clip,rate,**options)
        # Half of an OK is nothing that the user wants to write.
        if re.fullmatch(r"\W*(ok|okay|オーケー|オッケー|オーケイ)\W*",decoded,re.I) and not voice_ok(decoded):decoded=""
    # Where the recogniser has not told the time of the words, they go on until the end.
    first,last=getattr(decoded,"span",(0.0,None) if decoded else None) or (None,None)
    if provisional:quiet=None if first is None else 0.0 if last is None else max(0.0,sum(map(len,clip))/rate-last)
    elif last is not None and isinstance(clip,Clip):
        clip.words_from(first)
        whole.started=max(whole.started,clip.started)
    sure=getattr(decoded,"sure",True)
    said,ok=split_ok(decoded)
    # Behind a forced cut the user may go on: the words are a text there.
    if ok and not getattr(clip,"continues",False):
        # Only at the end of what was said, and only after a pause. The controller looks at
        # the body once more. This code never submits or presses Enter.
        eligible=not provisional and bool(getattr(clip,"paused",False))
        # Usually, and when somebody speaks slowly: rather too early than too late.
        quick,slow=signal_takes(str(decoded))
        begins=0.0 if last is None or not said else max(first or 0.0,last-quick)
        if eligible and last is not None and clip.times:
            clip.ok_end=clip.time(last)
            if said:clip.ok_at=max(clip.started,clip.time(last-slow))
        if not provisional and not said and isinstance(clip,Clip):clip.alone=str(decoded)
        # None: the OK of somebody else, or it was too short to tell.
        if eligible and voice is not None and not command_voice_matches(part_of(clip,rate,begins or first,last),rate,voice):eligible=None
        # The recogniser hears it only without the video.
        elif clip is not whole and getattr(whole,"paused",False):eligible=None
        if not said:return (Draft("",quiet,sure) if provisional else ""),eligible
        decoded=Before(said,decoded)
    else:eligible=False
    if not decoded:
        return (Draft("",quiet,sure) if provisional else ""),False
    if provisional:
        return Draft(safe_text(rules(decoded,False),limit=None),quiet,sure),eligible
    rendered=rules(decoded)
    value=safe_text(rendered,limit=None)
    # Intentionally authored dictionary expansions and protected syntax stay literal.
    return SpokenPhrase(value,rendered==decoded and not _LITERAL_SIGNS.search(decoded)),eligible


USUAL="Windows の既定のマイク"
# Windows also counts the sound of the computer itself among the microphones.
COMPUTER=re.compile(r"ステレオ ?ミキサ|stereo ?mix|wave ?out|what u hear|loopback",re.I)
# None of these is taken without a question: there may be nobody at the other end.
NO_MICROPHONE=re.compile(COMPUTER.pattern+r"|ライン ?入力|\bline[ -]?in\b|virtual|vb-?audio|voicemeeter|cable output|steam streaming",re.I)
# The music in a wireless headset gets worse as soon as its microphone is used.
HEADSET=re.compile(r"Hands-?Free|ハンズフリー|^(（\d+）)?(ヘッドセット|Headset) \(",re.I)
def microphones(sd):
    """[(number of the device, its name, its rate), ...], the usual one of Windows first, if that is a microphone."""
    found=[(i,x) for i,x in enumerate(sd.query_devices()) if x["max_input_channels"]>0]
    # Every microphone is there once for each way into the sound system of Windows. MME takes any rate and any number of channels.
    ways=sd.query_hostapis()
    names=[" ".join(x["name"].split()) for _,x in found]
    # The other ways also tell of sockets without a plug and of wireless ones that are not connected.
    simple=[(i,x) for i,x in found if ways[x["hostapi"]]["name"]=="MME"] if any(way["name"]=="MME" for way in ways) else found
    usual=next((x["name"] for i,x in simple if i==ways[x["hostapi"]].get("default_input_device")),"")
    out=[]
    for i,x in simple:
        name=" ".join(x["name"].split())
        # MME ends a name after 31 letters.
        if len(x["name"])>=31:name=max((other for other in names if other.startswith(name)),key=len)
        inside=re.fullmatch(r"(.*?)\s*\(@.*;\s*\((.+?)\)\)",name)        # some have the name of a file in them
        if inside:name=f"{inside[1]} ({inside[2]})"
        # This one is whatever Windows uses when the microphone is opened.
        if re.search("サウンド マッパー|Sound Mapper",name):
            if COMPUTER.search(usual):continue
            name=USUAL
        out.append((i,name,int(x["default_samplerate"])))
    out.sort(key=lambda one:one[1]!=USUAL)
    # The number stands in front: the end of a long name is not seen.
    names=[name for _,name,_ in out]
    return [(i,f"（{names[:k].count(name)+1}）{name}" if name in names[:k] else name,rate) for k,(i,name,rate) in enumerate(out)]

class WaveIn(C.Structure):
    _fields_=[("maker",W.WORD),("product",W.WORD),("version",W.UINT),("name",W.WCHAR*32),("formats",W.DWORD),("channels",W.WORD),("reserved",W.WORD)]

def microphones_there():
    """What Windows has at this moment: (((name, its number), ...), the place of the usual one). None: it does not tell.
    Nothing is opened. The list of the sound library is only as new as the start of that library."""
    try:
        api=C.WinDLL("winmm")
        api.waveInGetDevCapsW.argtypes=[C.c_size_t,C.c_void_p,W.UINT]
        api.waveInMessage.argtypes=[C.c_void_p,W.UINT,C.c_size_t,C.c_size_t]
        found=[]
        for i in range(api.waveInGetNumDevs()):
            about,size,number=WaveIn(),W.ULONG(),""
            if api.waveInGetDevCapsW(i,C.byref(about),C.sizeof(about)):continue
            if not api.waveInMessage(i,0x812,C.addressof(size),0) and size.value:       # DRV_QUERYFUNCTIONINSTANCEIDSIZE
                text=C.create_unicode_buffer(size.value//2+1)
                if not api.waveInMessage(i,0x811,C.addressof(text),size.value):number=text.value
            found.append((" ".join(about.name.split()),number))
        usual,how=W.DWORD(),W.DWORD()
        wrong=api.waveInMessage(0xffffffff,0x2015,C.addressof(usual),C.addressof(how))       # DRVM_MAPPER_PREFERRED_GET
        return tuple(found),None if wrong or usual.value>=len(found) else usual.value
    except (OSError,AttributeError,ValueError):return None

def called(name):
    """What the user calls it: BT Mic-1A2B3C for ヘッドセット (BT Mic-1A2B3C Hands-Free)"""
    name=re.sub(r"^（\d+）","",name)
    inside=re.search(r"\((.+)$",name)
    return re.sub(r"\s+Han\S*(\s+AG.*)?$","",re.sub(r"\)$","",inside[1])) if inside else name

def alike(a,b):
    """Two of one make? Then their names differ at the end only."""
    # Windows numbers the second one of a model: マイク (2- USB Audio Device)
    front=[re.sub(r"^（\d+）|\(.*$","",one) for one in (a,b)]
    a,b=(re.sub(r"^\d+- ?","",called(one)) for one in (a,b))
    if a==b:return front[0]==front[1]       # マイク and マイク配列 (Realtek(R) Audio) are two sockets of one chip
    i=next((i for i,(x,y) in enumerate(zip(a,b)) if x!=y),min(len(a),len(b)))
    return i>=6 and i*5>=3*max(len(a),len(b))

def like(name,real):
    """May it take the place of that one for good?"""
    return bool(real) and alike(name,real)

def best(devices,wanted="",last="",real="",new=(),never=(),careful=False,better=""):
    """The places in the list of those that may be used without a question, the best one first.
    wanted: the choice of the user. last: the one in use until now, real: what it is called. new: just connected.
    careful: nobody has asked for one. better: what the last one only takes the place of"""
    def rank(name):
        if name in never:return None
        if name==last and not better:return 0
        if name==wanted!=USUAL:return 1
        if NO_MICROPHONE.search(name) and name!=last:return None
        if like(name,better or real):return 2
        if name==last:return 2.3
        if alike(name,real):return 2.6
        if name==USUAL:return 3
        if name in new:return 4
        if HEADSET.search(name):return None if careful else 6
        return 5
    ranks=[rank(name) for _,name,_ in devices]
    return sorted((k for k,n in enumerate(ranks) if n is not None),key=lambda k:ranks[k])

BESIDE="前の文は、設定の「以前の本文」に残っています。\n"

def behind(event):
    """So many seconds ago the user has clicked. The window may have been busy since then."""
    ago=(C.WinDLL("kernel32").GetTickCount()-event.time)&0xffffffff
    return ago/1000 if event.time and ago<10000 else 0.0

UNREAD="設定を読めなかったので、初めの設定で動いています。打聞を開き直すと、元に戻ります。"

def settings(path):
    for wait in (0.03,0.06,0.12,0.3,None):
        try:
            value=json.loads(path.read_text(encoding="utf-8"))
            return value if isinstance(value,dict) else {}
        except PermissionError:
            # A virus scanner looks at it. If that does not end, no microphone is opened by itself: the user may have turned that off.
            if wait is None:return {"listen_in_chats":False,"unread":True}
            time.sleep(wait)
        except (OSError,ValueError):
            return {}

def get_pause(path):
    n=settings(path).get("pause_seconds")
    return float(n) if isinstance(n,(int,float)) and not isinstance(n,bool) and n in PAUSES else DEFAULT_PAUSE

def get_direct(path):
    return settings(path).get("direct_input") is True

def get_colour(path):
    name=settings(path).get("colour")
    return name if isinstance(name,str) and name in COLOURS else FIRST_COLOUR

def get_microphone(path):
    name=settings(path).get("microphone")
    return name if isinstance(name,str) else ""

def get_by_itself(path):
    """Does listening start by itself in the field of a chat? None: the user has not been asked"""
    value=settings(path).get("listen_in_chats")
    return value if isinstance(value,bool) else None

def get_place(path):
    """Where the user has put the strip: its right edge, its top, and whether it stands on the taskbar. None: nowhere yet"""
    n=settings(path).get("place")
    if isinstance(n,list) and len(n)==3 and all(type(x) is int and abs(x)<100000 for x in n[:2]) and type(n[2]) is bool:return tuple(n)
    return None

def get_returns(path):
    """Does the strip go back to the middle whenever the large window closes?"""
    return settings(path).get("returns_to_middle") is not False

def get_signals(path):
    """The words that enter a text"""
    n=settings(path).get("signals")
    good=[one for one in n if isinstance(one,str) and one==signal_text(one)!=""][:Signals.MOST] if isinstance(n,list) else []
    return tuple(dict.fromkeys(good)) or (FIRST_SIGNAL,)

def get_keys(path):
    """-> which key does what, and which of them the user has chosen"""
    n=settings(path).get("keys")
    own={}
    for action,key in (n if isinstance(n,dict) else {}).items():
        if action not in KEYS:continue
        if key is None:own[action]=None
        elif isinstance(key,list) and len(key)==2 and all(type(x) is int for x in key) and 0<=key[0]<8 and not key_trouble(tuple(key)) and tuple(key) not in own.values():own[action]=tuple(key)
    # A key that the user has given to something else does that, and nothing else.
    return {action:own[action] if action in own else None if key in own.values() else key for action,key in KEYS.items()},set(own)

def save_setting(path,key,value):
    """Change one setting. The others stay as they are."""
    tmp=path.with_suffix(".editing")
    for wait in (0.03,0.06,0.12,None):
        try:
            # Read here, not by settings(): a file that cannot be read just now is not an empty one.
            try:now=json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError,ValueError):now={}
            tmp.write_text(json.dumps({**(now if isinstance(now,dict) else {}),key:value}),encoding="utf-8")
            return tmp.replace(path)
        except PermissionError:         # somebody looks at the file just now, a virus scanner for example
            if wait is None:raise
            time.sleep(wait)

def joined(before,text):
    """A phrase after the character before the cursor. Only two Latin words need a blank between them."""
    last=(before or "")[-1:]
    return (" " if last.isascii() and last.isalnum() and text[:1].isascii() and text[:1].isalnum() else "")+text

def follows(before,text):
    """What stands between two sentences of the body: nothing in Japanese, a blank before a Latin word behind Latin letters or signs."""
    last=before[-1:]
    return " " if last.isascii() and not last.isspace() and last and text[:1].isascii() and text[:1].isalnum() else ""

SHORT_DONE_STAYS=15         # seconds
MARGIN=32+16+58+29          # what the edges and the microphone take from the width of the large window
SMALL_WIDTH,SMALL_HEIGHT,SETTINGS_WIDTH,LARGE_WIDTH,LARGE_HEIGHT=428,44,460,680,632
SMALL_MARGIN=7+32+8+5       # the same in the strip

NOT_YET="まだ入れていません。"
ADVICE={
    "文字を選択中":"欄の文字が選ばれたままです。入れたい所をクリックして、もう一度入れてください。",
    "別のウィンドウ":"別の画面に替わりました。入れたい欄をクリックして、「入れる」を押してください。",
    "ウィンドウが閉じた":"入れる先が閉じています。入れたい欄をクリックして、「入れる」を押してください。",
    "カーソルが移動":"カーソルが別の所へ移りました。入れたい所をクリックして、「入れる」を押してください。",
    "パスワード欄":"パスワード欄には入れません。別の欄をクリックして、「入れる」を押してください。",
    "アドレス欄":"アドレス欄には入れません。ページの中の欄をクリックして、「入れる」を押してください。",
    "読み取り専用":"ここは読むだけの所で、文字を入れられません。別の欄をクリックして、「入れる」を押してください。",
    "端末":"端末（PowerShellなど）には入れません。改行でコマンドが動くのを防ぐためです。",
    "キーが押されたまま":"キーかマウスのボタンが押されたままでした。離して、もう一度「入れる」を押してください。",
    "打聞の画面":"打聞の画面が前にあります。入れたい欄をクリックして、「入れる」を押してください。",
    "一覧の項目":"一覧の項目が選ばれています。入れたい所をクリックして、「入れる」を押してください。",
    "クリップボードを使用できない":"ほかのソフトがコピーの機能を使っています。少し待って、もう一度「入れる」を押してください。",
    "クリップボードが変化":"ほかのソフトがコピーの内容を変えました。もう一度「入れる」を押してください。",
    "入れる欄が未選択":"入れる欄が決まっていません。入れたい欄をクリックして、「入れる」を押してください。",
    "コピー中の内容を戻せない":"コピーしてある内容（表やファイルなど）を、後で元に戻せません。上書きしてよければ、もう一度「入れる」を押してください。",
    "前のコピーの復元待ち":"前の貼り付けの後片付け中です。数秒待って、もう一度「入れる」を押してください。",
}

def advice(reason):
    """What has not happened, why, and the one thing that the user can do. Fixed texts only."""
    return NOT_YET+(ADVICE.get(reason) or ADVICE.get(reason.split("・")[0]) or f"入れる欄を確かめられません（{reason}）。入れたい欄をクリックして、「入れる」を押してください。")

def mic_trouble(exc,again=False):
    """-> (what the user can do, the number in the message of the system or an empty text). Nothing else of that message is kept.
    again: the microphones were looked for once more, and it is no better"""
    number=re.search(r"0x0*([0-9A-Fa-f]{2,8})\b",str(exc)) or re.search(r"(-\d{4})\b",str(exc))
    return MIC_DENIED if microphone_denied() else MIC_BAD+(MIC_AGAIN if again else "接続を確かめて、マイクのボタンを押してください。"),number[1] if number else ""

def why_not_ready(exc):
    """What the user can do when the recogniser could not be loaded."""
    code=getattr(exc,"winerror",None)
    # The import of a library only passes on the sentence of Windows, in its language, and cffi the number as 0x11c7.
    if code==4551 or "4551" in str(exc) or "0x11c7" in str(exc) or (C.FormatError(4551) or "4551").strip() in str(exc):return BLOCKED
    if isinstance(exc,MemoryError) or code in (8,14,1455) or "not enough memory" in str(exc):return NO_MEMORY
    if isinstance(exc,(Damaged,ImportError,OSError)):return NO_FILES
    return BROKEN

def ask_blind(label):
    return (f"{NOT_YET}{label} の画面から{NO_FIELD}。入れたい所にカーソルを置いてあれば、もう一度「入れる」を押すと、そこへ貼り付けます。"
            "端末のようにコマンドを打つ画面では、押さないでください。改行で動くことがあります。")

COPY_LOST="コピー中の内容を戻せない"
NO_FIELD="入力欄の情報が届きません"
UNSURE="貼り付けましたが、入ったか確認できません。"
UNSURE_MORE=UNSURE+"入っていれば、本文から前の文だけを消してから、「入れる」を押してください。"
MIC_BAD="マイクを使えません。"
MIC_AGAIN="設定で、別のマイクを選んでください。"
MIC_DENIED="Windows がマイクを止めています。Windows の設定の「プライバシーとセキュリティ」から「マイク」を開き、マイクへのアクセスの項目をすべてオンにしてください。"
NO_DEVICE="マイクが見つかりません。つないでから、マイクのボタンを押してください。"
LOOKING="マイクを探しています。"
SWITCHING="マイクが切れました。つながっているマイクに替えています。"
MIC_LOST="マイクが切れたため、聞き取りを止めました。"
MIC_SILENT="マイクから音声が届かなくなったため、聞き取りを止めました。"
CONNECT="別のマイクをつなぐと、続けて聞き取ります。"
BROKEN="準備できませんでした。打聞を開き直してください。"
NO_FILES="必要なファイルが足りないか、壊れています。準備に使った install.py を、もう一度実行してください。"
NO_MEMORY="メモリが足りません。ほかのソフトを閉じてから、打聞を開き直してください。"
BLOCKED="Windows の「スマート アプリ コントロール」などが、打聞の部品を止めました。説明書（README.md）の「故障かなと思ったら」を見てください。"
STUMBLED="うまく動かなかった所があります。続くときは、本文をコピーしてメモ帳などに貼ってから、打聞を開き直してください。"
RESCUED="前回は途中で終わっていました。残っていた文は、設定の「以前の本文」にあります。"
OTHER_MIC="前に選んだマイクがないので、いまつながっているマイクを使います。"
STOPPED="聞き取りを止めました。"
GO_ON="続ける時は、マイクのボタンを押してください。"
DRAINING=STOPPED+"残りの音声を文字にしています。"
MIC_OFF="聞き取りを止めています。マイクのボタンで再開できます。"
HEARD="認識中　"
READY="入れたい欄をクリックしてください。チャットならそのまま話せます。"
TALK="マイクのボタンで話せます。"
UP_TO_HERE="ここまでを文字にしています。"
ADDED="最後の音声を本文に加えました。確認してから、もう一度「入れる」を押してください。"
CHECK=STOPPED+"本文を確認して、「入れる」を押してください。"
FRESH="話した文を確認してください。"
SOON="今のクリックでは入れていません。入れる時は、もう一度「入れる」を押してください。"
SOON_AWAY="今のクリックでは消していません。消す時は、もう一度「消す」を押してください。"
GONE_ON="聞き取りを再開しました。"
WORDS_SECONDS=4.0       # to say a signal once
# What the large window need not say: its text, its button and its microphone show it.
ROUTINE=("聞き取り中","話した文を確認して",CHECK,GONE_ON,STOPPED+GO_ON,HEARD,DRAINING,UP_TO_HERE,READY,"準備しています")
# With these the user has to do something: they stand there in the colour of a warning.
ALARMS=(NOT_YET,UNSURE,MIC_BAD,MIC_DENIED,NO_DEVICE,BROKEN,NO_FILES,NO_MEMORY,BLOCKED,STUMBLED,MIC_LOST,SWITCHING,"音声の一部","マイクから音声が")
CLOSING="入れた文を確かめています。数秒待ってから閉じてください。"
STILL_WAITS="まだ本文に足していない文があります。足すかどうかを選んでください。"
def ok_again():return f"まだ入れていません。本文を直したあとに、もう一度「{SIGNALS.phrases[0]}」と言ってください。"
NO_BODY="まだ本文がありません。先に本文を話してください。"
NOTHING_THERE="消す本文はありません。"
RESUMES="入力欄に戻ると、聞き取りを続けます。"
CUT_OFF="録音が途切れました。マイクを確かめて、もう一度押してください。"
# Two sentences, and the OK as it will be said later: that is what the voice is compared with most often.
def to_read():return "今日は音声入力のテストをしています。いい天気ですね。"+SIGNALS.phrases[0]
OTHER_VOICE="登録した声かどうか分からなかったので、入れていません。「入れる」を押してください。"
# It is like the registered voice, but not enough: said again it counts.
SAY_AGAIN="登録した声かどうか分からなかったので、入れていません。もう一度言うか、「入れる」を押してください。"
def ok_hint(key=""):
    """key: the shortcut for the same"""
    return "続けて話せます。"+(f"「{SIGNALS.phrases[0]}」か {key} で入ります。" if key else f"声なら「{SIGNALS.phrases[0]}」で入ります。")
def keys_taken(names):return "キーの "+" と ".join(names)+" は、ほかのソフトが使っています。設定の「合図とキー」で変えられます。"
BOX_FIRST="本文があるので、続きもここに足します。入れるか消した後は、カーソルのある欄へそのまま入れます。"
class LastResult:
    """What became of the last text, for the settings. As long as nothing is wrong only the number of the version stands there; a click on it shows the rest.
    No transcript, title or log is retained."""
    def __init__(self,ui,ttk,look):
        self.look=look
        self.frame=frame=ttk.Frame(ui,name="last_result")
        frame.columnconfigure(0,weight=1)
        def cell(key,row,column,text):
            label=ttk.Label(frame,name=key,text=text,style="Tiny.TLabel",anchor="w",wraplength=look.px(300 if row==2 else 390))
            label.grid(row=row,column=column,columnspan=2-(row==2),sticky="ew" if column==0 else "se")
            return label
        self.delivery,self.target=cell("delivery",0,0,""),cell("target",1,0,"")
        self.dictionary=cell("dictionary",2,0,"辞書　－")
        build=cell("build",2,1,"打聞 "+VERSION)
        build.configure(cursor="hand2")
        build.bind("<Button-1>",lambda _:self.open(not self.opened))
        self.action="OK"
        self.covered=None       # what stood in the first line before the microphone failed
        self.wrong=self.words_wrong=self.opened=False
        look.follow(self.dictionary,self.ink)
        self.open(False)

    def ink(self,c):
        self.dictionary.configure(foreground=c["bad" if self.words_wrong else "dim"])

    def open(self,opened):
        self.opened=opened
        self.put()

    def put(self,delivery=None,target=None,wrong=None):
        """A line without a text takes no room, nor does one that nobody needs."""
        if wrong is not None:self.wrong=wrong
        for label,text,needed in ((self.delivery,delivery,self.wrong),(self.target,target,self.wrong),(self.dictionary,None,self.words_wrong)):
            if text is not None:label.configure(text=text)
            wanted=bool(str(label.cget("text"))) and (needed or self.opened)
            if wanted!=bool(label.winfo_manager()):label.grid() if wanted else label.grid_remove()

    def accept(self,action):
        self.action,self.covered=action,None
        self.put(action+"受付","",False)

    def words(self,rules,trouble=""):
        """What the dictionary has done. No word of it is shown."""
        trouble=trouble or rules.trouble or (f"{rules.bad[0]}行目{'など' if len(rules.bad)>1 else ''}は読めないので使っていません。" if rules.bad else "")
        self.dictionary.configure(text=f"辞書　{rules.count}件"+(f"　　直近の文で {rules.changed}か所を変換" if rules.changed is not None else "")+
                                  ("　　"+trouble if trouble else ""))
        self.words_wrong=bool(trouble)
        self.ink(self.look.c)
        self.put()

    def microphone(self,number):
        """The microphone could not be opened."""
        if self.covered is None:self.covered=str(self.delivery.cget("text")),self.wrong
        self.put("マイクを使えません"+(f"　番号 {number}" if number else ""),wrong=True)

    def hears(self):
        """It could be opened again."""
        if self.covered is not None:self.put(self.covered[0],wrong=self.covered[1])
        self.covered=None

    def failed(self,text):
        """Something of the program itself does not work. text: what the system says about it"""
        self.covered=None
        self.put(shorter(" ".join(text.split()),160),"",True)

    def refused(self,reason):
        self.covered=None
        self.put(self.action+" → 入れずに停止　"+reason,wrong=True)

    def show(self,tx):
        self.covered=None
        self.put(target=f"入れた先　{tx.spot.label}　　欄　{tx.spot.kind or '－'}　　カーソル　{tx.caret}")
        if tx.result=="中止":
            self.refused(tx.reason)
        elif tx.result=="入力済":
            self.put(self.action+" → 入力済（未送信）",wrong=False)
        else:
            self.put(self.action+" → 貼り付け済・"+tx.reason,wrong=True)

# ---- how everything looks ----

# Every colour is one thing in another material, like the dials of one watch: a calm ground, everything on it in the tone of the ground, and a little gold.
# Gold is only a line, the voice, a tick, the words that were put right, and in the dark colours the knob of a switch that is on. It never fills an area.
# ground: the window. paper: under a text. low, mid, high: steps away from the ground. mark: marked text. edge: the frame of the window. rule: a line to write on.
# dim, sub, act, ink, strong: letters, from quiet to loud. act is for a word that can be pressed.
# main: the one button of a window that goes on. soft: the button beside it. on: a switch that is on. fresh: what was put right.
# rest: the microphone while it does not listen. track: the ring under the voice. icon: the picture of the program. bad: the user has to do something.
_ROLES="""ground paper low mid high mark edge rule dim sub act ink strong focus knob main main_over main_down on_main
        main_rim soft soft_over accent on_accent on on_sign fresh rest rest_over on_rest rest_rim track icon on_icon bad bad_ground""".split()
def _scheme(name,dark,values):
    return dict(zip(_ROLES,("#"+v for v in values.split()),strict=True),name=name,dark=dark)
COLOURS={
    "navy":_scheme("濃紺",True,
        "1B2944 233250 253553 2C3D5F 425478 3F5682 334569 7888A7 9CA7BA B1B9CA C8D6F1 F1F3F7 FFFFFF 94A5C5 B5BECF 293A5A 334569 22304E F5F0E4 "
        "958153 25334F 2D3D5D E5C98B 1B2944 61759A EDD7A6 EDD7A6 32456C 3C517B F1F3F7 32456C 425477 35486D EDDCB9 E18870 72412F"),
    "green":_scheme("深緑",True,
        "133328 1A3C30 1D3F33 23493B 3A6052 326452 2A5143 6F9083 97ACA3 ADBDB6 C2DDD2 EFF4F2 FFFFFF 8BAE9F B2C2BB 214538 295143 193B2F F5F0E4 "
        "958153 1E3D32 25483B E5C98B 133328 577E6F EDD7A6 EDD7A6 265242 305F4E EFF4F2 265242 3A6052 2B5445 EDDCB9 E18870 72412F"),
    "wine":_scheme("ボルドー",True,
        "431C22 4E242A 51262D 5D2E35 77444B 80414A 67353C A47C80 B99FA1 C8B3B5 EFCCCF F7F1F2 FFFFFF C2989C CEB7B9 582B31 68353C 4C2329 F6EFE4 "
        "987F55 4E262C 5C2F35 E9C78E 431C22 96656B F0D5A8 F0D5A8 69333B 793E46 F7F1F2 69333B 76444B 6C363E EFDBBB E18870 72412F"),
    "brown":_scheme("焦茶",True,
        "37251C 422E24 443026 4F392D 674F43 6D5041 584034 998277 B1A39C C2B6B1 E4D2C9 F7F2F0 FFFFFF B69F94 C7BBB5 4B352A 584034 402C23 F5F0E4 "
        "958153 422F26 4E392E E5C98B 37251C 886E62 EDD7A6 EDD7A6 594033 674B3D F7F2F0 594033 674F43 5B4336 EDDCB9 E18870 72412F"),
    "black":_scheme("墨",True,
        "1A1817 242220 272423 302E2C 494645 4C4846 393634 8A8785 A7A6A5 BAB8B8 D7D5D4 F7F2F0 FFFFFF A7A4A2 BFBDBC 2C2A28 393634 22201F F5F0E4 "
        "958153 252322 302E2C E5C98B 1A1817 7C726D EDD7A6 EDD7A6 393634 464341 F7F2F0 393634 494644 3C3937 EDDCB9 E18870 72412F"),
    "champagne":_scheme("シャンパン",False,
        "ECE5D8 FCFAF6 E2D9C9 DBD1BF BAAF9B E5D7BF CCC0AC 898071 676156 5C564C 2F3E5C 1F2B42 121D30 5F7295 FFFFFF F4EEE3 FAF6EE E7DECE 263759 "
        "B99964 E0D7C6 D6CCB9 A17B39 FFFFFF 806E5C FFFFFF 795215 F4EEE3 FAF6EE 273757 CCC0AC CCC1AD 384A6C F8E5C7 96412B FADCCC"),
    "celadon":_scheme("青磁",False,
        "D4DFDB F8FBFA C6D4CF BECDC7 9BACA6 C1D6CE ACBEB7 6F7C77 56605C 4C5652 254541 182F2C 0C201D 587974 FFFFFF DFE8E4 E8EEEC CCD9D4 1A3E39 "
        "B69661 C4D3CD B8C8C2 9B7533 FFFFFF 657A72 FFFFFF 795215 DFE8E4 E8EEEC 1D3D39 ACBEB7 ADBEB7 2F504B F8E5C7 96412B FADCCC"),
    "silver":_scheme("銀",False,
        "E0E1E3 FAFAFB D3D6D8 CBCED0 AAADAF CFD7DD BBBEC1 7B7D7F 606263 525355 2F3F50 25292F 171B20 6B727B FFFFFF E9EBEC F1F2F3 D9DBDD 2F363E "
        "B69661 D1D4D6 C7C9CB 9E7836 FFFFFF 70757A FFFFFF 795215 E9EBEC F1F2F3 2F363D BBBEC1 BCBFC1 414950 F8E5C7 96412B FADCCC"),
    "white":_scheme("白磁",False,
        "F4F3F0 FFFFFF E9E7E3 E1DFDB BFBDB9 DDD9D0 D1CFCA 83817E 63625F 585654 3C3730 23211E 151311 75716B FFFFFF FFFFFF FCF8F0 EEECE9 302D29 "
        "B99964 E7E5E1 DCDAD6 AB8443 FFFFFF 77746E FFFFFF 795215 FFFFFF FCF8F0 302D2A D1CFCA D1CFCB 423F3B F8E5C7 96412B FADCCC")}
FIRST_COLOUR="navy"

class Look:
    """Letters, colours and the pictures of the buttons. The colours can change while everything is open, see wear."""
    def __init__(self,ui,tk,ttk,colour=FIRST_COLOUR):
        import numpy as np
        from tkinter import font as tkfont
        self.ui,self.tk,self.ttk,self.np=ui,tk,ttk,np
        self.k=max(1.0,float(ui.tk.call("tk","scaling"))*72/96)
        there=set(tkfont.families(ui))
        self.family=next((f for f in ("Noto Sans JP","Yu Gothic UI","Meiryo UI") if f in there),"TkDefaultFont")
        self.strong=next((f for f in (self.family+" Medium",self.family+" Semibold") if f in there),None)
        self.fonts={}           # for measuring
        self.letters={}         # size: {letter: its width}
        self.colour,self.c=colour,COLOURS[colour]
        self.kept,self.drawn=[],0           # Tk forgets a picture that nobody holds. drawn: how many of them are made, or made again
        self.makers=[]          # (what makes pictures, the number of its first one)
        self.follows=[]         # (widget, what gives it the colours that no style gives)
        self.made=set()         # the names of the parts that the styles are made of
        self.theme=ttk.Style(ui)

    def draw(self,how):
        """how: makes pictures, always as many and as large. In other colours the same pictures are painted again, so everything that shows one follows."""
        self.makers.append((how,len(self.kept)))
        self.drawn=len(self.kept)
        return how()

    def follow(self,widget,how):
        """how: gives the widget its colours. Now, and whenever they change."""
        how(self.c)
        self.follows=[(w,h) for w,h in self.follows if w.winfo_exists()]+[(widget,how)]

    def wear(self,colour):
        """Other colours, for what is open and for what comes later. Nothing is made anew: no text, no cursor and no place gets lost."""
        self.colour,self.c=colour,COLOURS[colour]
        for how,first in self.makers:
            self.drawn=first
            how()
        self.drawn=len(self.kept)
        for widget,how in self.follows:
            if widget.winfo_exists():how(self.c)
        # The list of a field that was opened once lives on, and its colours come from no style.
        call,c,rest=self.ui.tk.call,self.c,["."]
        while rest:
            name=rest.pop()
            rest.extend(self.ui.tk.splitlist(call("winfo","children",name)))
            if str(call("winfo","class",name))=="Listbox":call(name,"configure",*(x for key,ink in self.LIST for x in ("-"+key.lower(),c[ink])))

    LIST=(("background","low"),("foreground","ink"),("selectBackground","high"),("selectForeground","ink"))

    def element(self,name,*pictures,**options):
        if name not in self.made:self.theme.element_create(name,"image",*pictures,**options)
        self.made.add(name)

    def px(self,n):
        return round(n*self.k)

    def font(self,size,strong=False):
        if strong and self.strong:return self.strong,-self.px(size)
        return (self.family,-self.px(size),"bold") if strong else (self.family,-self.px(size))

    # A line does not begin with these, and does not end with those.
    NOT_FIRST=frozenset("、。，．・：；:;,.!?！？」』）】］〉》)]}ー～々ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮ…％%")
    NOT_LAST=frozenset("「『（【［〈《([{")
    def measure(self,text,size):
        if size not in self.fonts:
            from tkinter import font as tkfont
            self.fonts[size]=tkfont.Font(self.ui,font=self.font(size))
        return self.fonts[size].measure(text)

    def cut(self,text,size,room):
        """The text, or its beginning with … when there is no room for the whole."""
        if len(text)*self.px(size)*1.4<=room:return text
        # Letter by letter: to ask Tk for every text of a long list would take a second.
        known,width,end=self.letters.setdefault(size,{}),0,0
        for letter in (*text,"…"):
            if letter not in known:known[letter]=self.measure(letter,size)
        for i,letter in enumerate(text,1):
            width+=known[letter]
            if width+known["…"]<=room:end=i
            if width>room:return text[:end]+"…"
        return text

    def fold(self,text,size,width,whole=True):
        """The text in lines, as somebody would set it by hand. Tk ends a line at any letter.
        whole: a text to be read at once. It may end a line early, after a 。 or 、 and to leave no single word for the last one.
        Without the ends of the lines it is the same text."""
        run,name=re.compile("[A-Za-z0-9]{2}|[ァ-ヺー]{2}"),re.compile("[一-鿿々]{2}")
        def bad(line,cut):
            return line[cut] in self.NOT_FIRST or line[cut-1] in self.NOT_LAST or line[cut] in " \u00a0" or run.match(line[cut-1:cut+1])
        def quoted(line,cut):
            """in the middle of 「入れる」"""
            a=line.rfind("「",max(0,cut-6),cut)
            return a>=0 and "」" not in line[a:cut] and "」" in line[cut:cut+6]
        def end(line,most):
            """The last good place for the end of the line, at most there"""
            cut=most
            while cut>most//2 and bad(line,cut):cut-=1
            if cut<=most//2:return most
            # A few letters earlier, if that keeps a name or the name of a button in one piece.
            return next((n for n in range(cut,max(cut-5,most//2),-1) if not bad(line,n) and not name.match(line[n-1:n+1]) and not quoted(line,n)),cut)
        def rows_of(line,early):
            """early: a row may end behind a 。 or 、, where that costs no row more"""
            rows=[]
            most=len(rows_of(line,False)) if early else 0
            while line and self.measure(line,size)>width:
                low,high=1,len(line)-1
                while low<high:
                    middle=(low+high+1)//2
                    if self.measure(line[:middle],size)<=width:low=middle
                    else:high=middle-1
                cut=next((n for n in range(low,low*2//5,-1) if line[n-1] in "。、" and line[n] not in self.NOT_FIRST and len(rows)+1+len(rows_of(line[n:],False))<=most),None) if early else None
                cut=cut or end(line,low)
                rows.append(line[:cut])
                line=line[cut:]
            if whole and rows and len(line)<4:
                both=rows.pop()+line
                cut=end(both,max(1,len(both)-5))
                rows.append(both[:cut])
                line=both[cut:]
            return [*rows,line]
        return "\n".join(row for line in text.split("\n") for row in rows_of(line,whole))

    # pictures

    @staticmethod
    def rgb(colour):
        return tuple(int(colour[i:i+2],16) for i in (1,3,5))

    def picture(self,width,height,*layers):
        """layers: (colour, how much of it) from the back to the front. how much: 0 to 1 for every pixel"""
        import base64
        import struct
        import zlib
        np=self.np
        colour,alpha=np.zeros((height,width,3)),np.zeros((height,width))
        for ink,cover in layers:
            cover=np.clip(cover,0,1)
            whole=cover+alpha*(1-cover)
            colour=(np.array(self.rgb(ink))*cover[...,None]+colour*(alpha*(1-cover))[...,None])/np.maximum(whole,1e-6)[...,None]
            alpha=whole
        data=np.dstack([colour,alpha*255]).round().astype(np.uint8)
        rows=b"".join(b"\0"+row.tobytes() for row in data)
        chunk=lambda tag,body:struct.pack(">I",len(body))+tag+body+struct.pack(">I",zlib.crc32(tag+body))
        png=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",width,height,8,6,0,0,0))+chunk(b"IDAT",zlib.compress(rows,1))+chunk(b"IEND",b"")
        data=base64.b64encode(png).decode("ascii")
        if self.drawn==len(self.kept):self.kept.append(self.tk.PhotoImage(master=self.ui,data=data,format="png"))
        else:self.kept[self.drawn].configure(data=data)
        self.drawn+=1
        return self.kept[self.drawn-1]

    def grid(self,width,height):
        np=self.np
        return np.meshgrid(np.arange(width)+0.5,np.arange(height)+0.5)

    def box(self,width,height,radius,inset=0.0):
        """How much of every pixel is inside of a rectangle with round corners."""
        np=self.np
        x,y=self.grid(width,height)
        qx=np.abs(x-width/2)-(width/2-inset-radius)
        qy=np.abs(y-height/2)-(height/2-inset-radius)
        far=np.hypot(np.maximum(qx,0),np.maximum(qy,0))+np.minimum(np.maximum(qx,qy),0)-radius
        return np.clip(0.5-far,0,1)

    def stroke(self,x,y,ax,ay,bx,by,thick):
        """A line with round ends, given at 100 %."""
        np,k=self.np,self.k
        ax,ay,bx,by=(v*k for v in (ax,ay,bx,by))
        t=np.clip(((x-ax)*(bx-ax)+(y-ay)*(by-ay))/max((bx-ax)**2+(by-ay)**2,1e-9),0,1)
        return np.clip(0.5+thick*k/2-np.hypot(x-ax-t*(bx-ax),y-ay-t*(by-ay)),0,1)

    # the parts of the windows

    RING=4          # pixels at 100 %: the room around a button for the line that shows where the keyboard is
    WORD=12         # so far a word that can be pressed stands from the edge of its button
    EDGE=32         # the edge of everything at the left and at the right of a window

    def ends(self,style):
        """The room at the right of a button whose neighbour is the edge of the window, in a row that keeps EDGE-WORD free."""
        return 0 if style=="TButton" else self.px(self.WORD-self.RING)

    def build(self):
        if "clam" in self.theme.theme_names():self.theme.theme_use("clam")
        self.draw(self.styles)
        self.signs=self.draw(lambda:(self.sign(32),self.sign(16)))

    def styles(self):
        """The styles of the widgets."""
        theme,px,c=self.theme,self.px,self.c
        for key,value in (("font",self.font(13)),*((key,c[ink]) for key,ink in self.LIST),("borderWidth",0),("highlightThickness",0),("activeStyle","none")):
            self.ui.option_add("*TCombobox*Listbox."+key,value)
        ground=c["ground"]
        theme.configure("ComboboxPopdownFrame",background=c["high"],borderwidth=1,relief="flat")
        theme.configure("TFrame",background=ground)
        # The frame that every label has would move its letters two pixels away from the edge.
        theme.layout("TLabel",[("Label.padding",{"sticky":"nswe","children":[("Label.label",{"sticky":"nswe"})]})])
        theme.configure("TLabel",background=ground,foreground=c["ink"],font=self.font(13))
        for kind,size,ink in (("Text",15,"ink"),("Line",13,"ink"),("Under",12,"sub"),("Say",15,"sub"),("Sub",13,"sub"),("Dim",13,"dim"),("Small",12,"dim"),("Tiny",11,"dim")):
            theme.configure(f"{kind}.TLabel",background=ground,foreground=c[ink],font=self.font(size))
        theme.configure("Tip.TLabel",background=c["mid"],foreground=c["ink"],font=self.font(12))
        # Without a name: only its word. Soft: a dark ground. Main and Hero: the one thing that goes on.
        words=("act","strong","strong","rule")
        for style,behind,fills,inks,radius,pad,size,strong in (
                ("TButton",ground,(None,"low","mid",None),words,8,(8,4),13,False),
                ("Slim.TButton",ground,(None,"low","mid",None),words,8,(6,4),13,False),
                ("Sign.TButton",ground,(None,"low","mid",None),words,8,(5,4),13,False),
                ("Low.TButton",ground,(None,"low","mid",None),words,6,(8,1),13,False),
                ("Row.TButton",c["mid"],(None,"high","mark",None),words,6,(8,1),13,False),
                ("Soft.TButton",ground,("soft","soft_over","low",None),("ink","strong","ink","dim"),8,(18,7),13,False),
                ("Main.TButton",ground,("main","main_over","main_down","low"),("on_main","on_main","on_main","dim"),8,(18,7),13,True),
                ("Hero.TButton",ground,("main","main_over","main_down","low"),("on_main","on_main","on_main","dim"),8,(24,9),15,True),
                ("Wait.TButton",ground,("low","mid","low","low"),("sub","ink","sub","dim"),8,(24,9),15,True)):
            self.button(style,[c[f] if f else None for f in fills],radius,pad,c["main_rim"] if fills[0]=="main" else None)
            theme.configure(style,background=behind,foreground=c[inks[0]],font=self.font(size,strong),anchor="center",borderwidth=0,padding=0,shiftrelief=0,width=0)
            theme.map(style,background=[],foreground=[("disabled",c[inks[3]]),("pressed",c[inks[2]]),("active",c[inks[1]])])
        self.field()
        self.box_and_switch()
        self.combobox()
        self.scrollbar()
        self.list()
        self.swatches()

    def button(self,style,fills,radius,pad,rim=None):
        """One picture for every state, stretched in the middle."""
        px,edge=self.px,self.px(self.RING)
        r=px(radius)
        # Windows needs as long for a small piece as for a large one. So the middle, which is repeated, is wide.
        wide,high=2*(edge+r)+px(48),2*(edge+r)+px(12)
        inside=self.box(wide,high,r,edge)
        outer=self.box(wide,high,r+edge*0.7,edge*0.3)-self.box(wide,high,r+edge*0.7-px(1.5),edge*0.3+px(1.5))
        line=inside-self.box(wide,high,max(1,r-px(1)),edge+px(1))
        def drawn(fill,focus):
            return self.picture(wide,high,*([(fill,inside)] if fill else []),*([(rim,line)] if rim and fill!=fills[3] else []),*([(self.c["focus"],outer)] if focus else []))
        normal,over,down,off=fills
        name=style.replace(".","_")+"_ground"
        self.element(name,drawn(normal,False),("disabled",drawn(off,False)),("pressed","focus",drawn(down,True)),("pressed",drawn(down,False)),
                                  ("active","focus",drawn(over,True)),("active",drawn(over,False)),("focus",drawn(normal,True)),
                                  width=1,height=1,border=edge+r,padding=(edge+px(pad[0]),edge+px(pad[1])),sticky="nsew")
        self.theme.layout(style,[(name,{"sticky":"nswe","children":[("Button.label",{"sticky":""})]})])

    def field(self):
        """A field is a line to write on. The line is stronger where the keyboard is."""
        px,c=self.px,self.c
        wide,high=px(160),px(24)
        def line(ink,thick):
            y=self.grid(wide,high)[1]
            return self.picture(wide,high,(c["ground"],y*0+1),(ink,(y>high-thick)*1.0))
        self.element("Uchigiki_line",line(c["rule"],px(1)),("disabled",line(c["mid"],px(1))),("focus",line(c["accent"],px(1.5))),("active",line(c["sub"],px(1))),
                                  width=1,height=1,border=(1,1,1,px(3)),padding=(0,px(4),0,px(6)),sticky="nsew")
        self.theme.layout("TEntry",[("Uchigiki_line",{"sticky":"nswe","children":[("Entry.padding",{"sticky":"nswe","children":[("Entry.textarea",{"sticky":"nswe"})]})]})])
        self.theme.configure("TEntry",background=c["ground"],fieldbackground=c["ground"],foreground=c["ink"],insertcolor=c["accent"],insertwidth=max(1,px(1.5)),
                             selectbackground=c["mark"],selectforeground=c["ink"],padding=0)
        self.theme.map("TEntry",foreground=[("disabled",c["dim"])],fieldbackground=[],background=[])

    def box_and_switch(self):
        np,px,edge,c=self.np,self.px,self.px(2),self.c
        # the box with a tick
        size=px(16)+2*edge
        def box(on,focus,off=False):
            whole=self.box(size,size,px(4),edge)
            rim=whole-self.box(size,size,px(3),edge+px(1))
            x,y=(v-edge for v in self.grid(size,size))
            tick=np.maximum(self.stroke(x,y,4.2,8.3,7,11,1.6),self.stroke(x,y,7,11,11.8,5.2,1.6))
            ring=self.box(size,size,px(5),0)-self.box(size,size,px(4),px(1))
            layers=[(c["rule"] if off else c["on"],whole),(c["on_sign"],tick)] if on else [(c["mid"] if off else c["dim"],rim)]
            return self.picture(size,size,*layers,*([(c["focus"],ring)] if focus else []))
        # the switch
        wide,high=px(40)+2*edge,px(24)+2*edge
        def switch(on,focus,off=False):
            whole=self.box(wide,high,px(12),edge)
            x,y=self.grid(wide,high)
            at=wide-edge-px(12) if on else edge+px(12)
            knob=np.clip(0.5-(np.hypot(x-at,y-high/2)-px(9)),0,1)
            ring=self.box(wide,high,px(13),0)-self.box(wide,high,px(12),px(1))
            return self.picture(wide,high,(c["low"] if off else c["on"] if on else c["high"],whole),
                                (c["rule"] if off else c["on_sign"] if on else c["knob"],knob),*([(c["focus"],ring)] if focus else []))
        for style,draw,gap in (("TCheckbutton",box,8),("Switch.TCheckbutton",switch,0)):
            element=style.replace(".","_")+"_sign"
            self.element(element,draw(False,False),("disabled","selected",draw(True,False,True)),("disabled",draw(False,False,True)),
                                      ("selected","focus",draw(True,True)),("selected",draw(True,False)),("focus",draw(False,True)),sticky="")
            inner=[(element,{"side":"left","sticky":""})]
            if gap:inner.append(("Checkbutton.padding",{"side":"left","sticky":"","children":[("Checkbutton.label",{"sticky":""})]}))
            self.theme.layout(style,inner)
            self.theme.configure(style,background=c["ground"],foreground=c["sub"],font=self.font(13),padding=(px(gap),px(4)))
            self.theme.map(style,background=[],foreground=[("disabled",c["dim"]),("active",c["ink"])])

    def combobox(self):
        """The value stands there as a word. That it can be changed is told by the sign behind it."""
        np,px,c=self.np,self.px,self.c
        r=px(8)
        wide,high=2*r+px(80),2*r+px(8)
        def ground(fill,focus):
            whole=self.box(wide,high,r)
            rim=whole-self.box(wide,high,r-px(1.5),px(1.5))
            return self.picture(wide,high,(c["ground"],whole*0+1),*([(fill,whole)] if fill else []),*([(c["focus"],rim)] if focus else []))
        self.element("Uchigiki_choice",ground(None,False),("disabled",ground(None,False)),("active",ground(c["low"],False)),("focus",ground(None,True)),
                                  width=1,height=1,border=r,padding=(px(12),px(5),px(8),px(5)),sticky="nsew")
        wide=px(16)
        x,y=self.grid(wide,wide)
        self.element("Uchigiki_choice_sign",self.picture(wide,wide,(c["dim"],np.maximum(self.stroke(x,y,4,6.3,8,10.3,1.3),self.stroke(x,y,8,10.3,12,6.3,1.3)))),sticky="")
        self.theme.layout("TCombobox",[("Uchigiki_choice",{"sticky":"nswe","children":[("Uchigiki_choice_sign",{"side":"right","sticky":""}),
                          ("Combobox.padding",{"expand":"1","sticky":"nswe","children":[("Combobox.textarea",{"sticky":"nswe"})]})]})])
        same=dict(fieldbackground=[("active",c["low"]),("readonly",c["ground"]),("disabled",c["ground"])],
                  selectbackground=[("active",c["low"]),("readonly",c["ground"])],background=[],
                  foreground=[("disabled",c["dim"]),("active",c["ink"])],selectforeground=[("active",c["ink"])])
        self.theme.configure("TCombobox",background=c["ground"],fieldbackground=c["ground"],foreground=c["act"],selectbackground=c["ground"],selectforeground=c["act"],insertwidth=0,padding=(0,0,px(6),0))
        self.theme.map("TCombobox",**same)

    def scrollbar(self):
        np,px,c=self.np,self.px,self.c
        style="Vertical.TScrollbar"
        wide,thick=px(10),px(4)
        r=thick/2
        size=2*px(3)+px(24)
        x,y=self.grid(wide,size)
        def thumb(ink):
            qx,qy=np.abs(x-wide/2),np.abs(y-size/2)-(size/2-r)
            return self.picture(wide,size,(c["ground"],x*0+1),(ink,np.clip(0.5-(np.hypot(qx,np.maximum(qy,0))-r),0,1)))
        self.element("Uchigiki.thumb",thumb(c["high"]),("pressed",thumb(c["dim"])),("active",thumb(c["dim"])),border=(0,px(3),0,px(3)),sticky="nsew")
        self.theme.layout(style,[("Vertical.Scrollbar.trough",{"sticky":"ns","children":[("Uchigiki.thumb",{"expand":"1","sticky":"nswe"})]})])
        self.theme.configure(style,background=c["ground"],troughcolor=c["ground"],bordercolor=c["ground"],lightcolor=c["ground"],darkcolor=c["ground"],borderwidth=0,relief="flat",width=wide)

    def list(self):
        """The rows of the dictionary. They have no frame and no heading: they stand under the two fields."""
        theme,px,c=self.theme,self.px,self.c
        theme.layout("Words.Treeview",[("Treeview.treearea",{"sticky":"nswe"})])
        theme.configure("Words.Treeview",background=c["ground"],fieldbackground=c["ground"],foreground=c["ink"],font=self.font(15),rowheight=px(34),borderwidth=0,relief="flat")
        theme.map("Words.Treeview",background=[("selected",c["mid"])],foreground=[("selected",c["strong"])])
        theme.configure("Words.Treeview.Cell",padding=(px(self.WORD)-4,0))         # the list itself adds 4 pixels
        # The same list while it asks: a tick stands at the end of what is chosen, and nothing else is marked.
        theme.layout("Ask.Treeview",theme.layout("Words.Treeview"))
        theme.configure("Ask.Treeview",background=c["ground"],fieldbackground=c["ground"],foreground=c["sub"],font=self.font(15),rowheight=px(34),borderwidth=0,relief="flat")
        theme.map("Ask.Treeview",background=[("selected",c["ground"])],foreground=[("selected",c["ink"])])
        theme.configure("Ask.Treeview.Cell",padding=(px(self.WORD)-4,0))
        x,y=self.grid(px(16),px(16))
        self.tick=self.picture(px(16),px(16),(c["accent"],self.np.maximum(self.stroke(x,y,1.6,8.4,5.6,12.4,1.8),self.stroke(x,y,5.6,12.4,14.2,3.4,1.8))))

    def scrolled(self,widget):
        """A scroll bar that is there only when there is something to scroll. It has no place of its own."""
        bar=self.ttk.Scrollbar(widget.master,orient="vertical",command=widget.yview)
        def moved(first,last):
            bar.set(first,last)
            if float(first)<=0 and float(last)>=1:bar.place_forget()
            elif not bar.winfo_manager():bar.place(in_=widget,relx=1,rely=0,relheight=1,anchor="ne")
        widget.configure(yscrollcommand=moved)
        return bar

    def swatches(self):
        """The colours to choose from, as round pieces with a line of gold. A ring stands around the chosen one.
        A small dark piece looks darker than a window, so it has the tone of its button. readonly: the keyboard is there because of a click, and shows no ring."""
        k,c=self.k,self.c
        size=2*round(17*k)
        x,y=self.grid(size,size)
        far=self.np.hypot(x-size/2,y-size/2)/k
        soft=lambda d:self.np.clip(0.5-d*k,0,1)
        disc,line=soft(far-11),soft(self.np.abs(far-10.5)-0.5)
        ring=lambda at,half:soft(self.np.abs(far-at)-half)
        for key,own in COLOURS.items():
            def drawn(*rings):
                return self.picture(size,size,(own["main" if own["dark"] else "ground"],disc),(c["main_rim"],line),*rings)
            chosen,held=(c["accent"],ring(13.7,0.7)),(c["focus"],ring(16.2,0.6))
            style=key+".Colour.TRadiobutton"
            self.element(key+"_colour",drawn(),("selected","focus","!readonly",drawn(chosen,held)),("selected",drawn(chosen)),("focus","!readonly",drawn(held)),("active",drawn((c["rule"],ring(14,0.5)))),sticky="")
            self.theme.layout(style,[(key+"_colour",{"sticky":""})])
            self.theme.configure(style,background=c["ground"],padding=0)
            self.theme.map(style,background=[])

    def sheet(self,size):
        """What a text to read or to write in looks like. Its colours come from inks."""
        px=self.px
        air=px(size*0.14)
        return dict(font=self.font(size),spacing1=air,spacing2=2*air,spacing3=air,padx=px(32),pady=px(14),insertwidth=max(2,px(2)),relief="flat",borderwidth=0,highlightthickness=0)

    def inks(self,text,ground="paper",ink="ink",**tags):
        """The colours of such a text. tags: name=(option, colour)"""
        def give(c):
            text.configure(background=c[ground],foreground=c[ink],insertbackground=c["accent"],selectbackground=c["mark"],selectforeground=c["ink"],inactiveselectbackground=c["mark"])
            for name,(option,colour) in tags.items():text.tag_configure(name,**{option:c[colour]})
        self.follow(text,give)

    # the microphone

    STEPS=24
    def dial(self,small=False):
        """The one round thing. At rest it is a button. While it listens it opens to a ring that fills with the voice.
        Every picture is (as it is, under the mouse, with the keyboard). small: for the strip"""
        np,k,c=self.np,self.k,self.c
        # the ring, half of its line, the disc, the line of the keyboard, all of it; how large the sign is
        at,half_line,whole,keyboard,out,part=(12.5,1.2,13.5,15.2,16,0.72) if small else (24,2,26,28,29,1)
        size=2*round(out*k)
        x,y=self.grid(size,size)
        mx,my=(x-size/2)/k,(y-size/2)/k
        soft=lambda far:np.clip(0.5-far*k,0,1)
        sx,sy=mx/part,my/part
        def line(ax,ay,bx,by,r):
            t=np.clip(((sx-ax)*(bx-ax)+(sy-ay)*(by-ay))/max((bx-ax)**2+(by-ay)**2,1e-9),0,1)
            return (np.hypot(sx-ax-t*(bx-ax),sy-ay-t*(by-ay))-r)*part
        body=line(0,-5.6,0,-0.8,3.1)
        low=np.where(sy>=-0.8,(np.abs(np.hypot(sx,sy+0.8)-6.0)-0.8)*part,1e3)
        cup=np.minimum(low,np.minimum(line(-6,-1.6,-6,-0.8,0.8),line(6,-1.6,6,-0.8,0.8)))
        sign=soft(np.minimum(body,np.minimum(cup,line(0,5.4,0,8.6,0.8))))
        slash,gap=soft(line(-7.6,-7.6,7.6,7.6,0.8)),1-soft(line(-7.6,-7.6,7.6,7.6,2.6))
        tick=np.maximum(soft(line(-7,0.6,-2.2,5.4,1.1)),soft(line(-2.2,5.4,7.4,-5,1.1)))
        far=np.hypot(mx,my)
        ring=soft(np.abs(far-at)-half_line)
        disc=soft(far-whole)
        turn=np.degrees(np.arctan2(mx,my))          # 0 at the bottom, 180 at the top
        def arc(half,start=0.0):
            """half: how far it goes to both sides, with round ends"""
            away=np.abs((turn-start+180)%360-180)
            ends=[soft(np.hypot(mx-at*np.sin(np.radians(start+s*half)),my-at*np.cos(np.radians(start+s*half)))-half_line) for s in (-1,1)]
            return np.maximum(np.where(away<=half,ring,0),np.maximum(*ends))
        focus=soft(np.abs(far-keyboard)-0.75)
        def drawn(ink,*behind,crossed=False,shape=sign,over=None):
            signs=[(ink,shape*gap),(ink,slash)] if crossed else [(ink,shape)]
            plain=self.picture(size,size,*behind,*signs)
            return plain,(self.picture(size,size,*over,*signs) if over else plain),self.picture(size,size,*behind,*signs,(c["focus"],focus))
        rim=(c["rest_rim"],soft(np.abs(far-whole+0.5)-0.5))
        rest=[(c["rest"],disc),rim],[(c["rest_over"],disc),rim]
        track=(c["mid"],ring)
        turning=lambda ink:[(track,(ink,arc(40,start=180-i*30))) for i in range(12)]
        return dict(idle=drawn(c["on_rest"],*rest[0],over=rest[1]),muted=drawn(c["sub"],(c["mid"],disc),crossed=True,over=[(c["high"],disc)]),
                    trouble=drawn(c["ink"],(c["bad"],ring),crossed=True,over=[(c["low"],disc),(c["bad"],ring)]),
                    listen=[drawn(c["ink"],(c["track"],ring),(c["accent"],arc(14+166*i/self.STEPS))) for i in range(self.STEPS+1)],
                    work=[drawn(c["dim"],*two) for two in turning(c["act"])],wait=[drawn(c["rule"],*two) for two in turning(c["dim"])],
                    done=drawn(c["accent"],(c["accent"],ring),shape=tick))

    def marks(self):
        """What the title of a window has at its right end, for the strip: (as it is, under the mouse) of the line and of the cross"""
        size=self.px(12)
        x,y=(v*12/size for v in self.grid(size,size))
        soft=lambda far:np_clip(0.5-far*size/12,0,1)
        np_clip,np=self.np.clip,self.np
        def line(ax,ay,bx,by):
            t=np.clip(((x-ax)*(bx-ax)+(y-ay)*(by-ay))/((bx-ax)**2+(by-ay)**2),0,1)
            return soft(np.hypot(x-ax-t*(bx-ax),y-ay-t*(by-ay))-0.55)
        return [[self.picture(size,size,(self.c[ink],shape)) for ink in ("sub","strong")] for shape in (line(1.5,6.5,10.5,6.5),np.maximum(line(2,2,10,10),line(2,10,10,2)))]

    def sign(self,size):
        """The picture in the title and in the task bar: a U that takes in a voice."""
        np=self.np
        x,y=(v*32/size for v in self.grid(size,size))
        soft=lambda d:np.clip(0.5-d*size/32,0,1)
        side=np.abs(x-16)
        cup=soft(np.where(y<16,np.hypot(side-8,np.maximum(8.2-y,0)),np.abs(np.hypot(side,y-16)-8))-1.8)
        voice=soft(np.hypot(side,np.maximum(np.abs(y-11.8)-3.6,0))-1.8)
        return self.picture(size,size,(self.c["icon"],self.box(size,size,size*0.22)),(self.c["on_icon"],np.maximum(cup,voice)))

    def title(self,window):
        """The window and the title that Windows puts above it, in one colour. An older Windows ignores the second."""
        def give(c):
            window.configure(background=c["ground"])
            window.iconphoto(False,*self.signs)
            self.paint_title(window)
        # Once, so that Windows has the window. While the colours change nothing may be drawn before all of them are there.
        window.update_idletasks()
        self.follow(window,give)
        # Tk makes the frame anew.
        window.bind("<Map>",lambda event:self.paint_title(window) if event.widget is window else None,add="+")

    def paint_title(self,window):
        try:
            dwm,user=C.WinDLL("dwmapi"),C.WinDLL("user32")
            user.GetAncestor.argtypes,user.GetAncestor.restype=[C.c_void_p,C.c_uint],C.c_void_p
            dwm.DwmSetWindowAttribute.argtypes=[C.c_void_p,C.c_uint,C.c_void_p,C.c_uint]
            top=user.GetAncestor(window.winfo_id(),2)
            for key,value in ((20,int(self.c["dark"])),(35,self.c["ground"]),(36,self.c["sub"]),(34,self.c["edge"])):
                if isinstance(value,str):
                    r,g,b=self.rgb(value)
                    value=r|g<<8|b<<16
                dwm.DwmSetWindowAttribute(top,key,C.byref(C.c_int(value)),4)
        except (OSError,AttributeError):pass

# ---- the dictionary: a correction in the body ----

_CONTENT="一-龯々ァ-ヺーｦ-ﾟA-Za-z0-9Ａ-Ｚａ-ｚ０-９"
_JOINS=("から","まで","って","より","など","とか","は","が","を","に","へ","と","も","や","の","で","か","、")
_STOPS=_JOINS+("さん","ちゃん","くん","さま","たち","です","だ","ます","まし","する","し","な","ね","よ","た","て","る")

_SIGNLIKE="[A-Za-z0-9Ａ-Ｚａ-ｚ０-９ァ-ヺーｦ-ﾟ]"
# One kanji that stands before a name without belonging to it. 絵 and 友 rather begin one: 絵|りか for 絵梨花
_AHEAD=set("朝 昼 夜 夕 今 春 夏 秋 冬 母 父 姉 妹 兄 弟 娘 妻 夫 君 私 僕 俺 彼 皆 人 方 時 後 前 次 先 日 月 火 水 木 金 土".split())
def _beside(t,p,behind):
    """The word that ends at p, or begins there. Empty: a word goes on across this place."""
    return next((t.text[x:y] for x,y,_ in t.words if p==(x if behind else y)),"")

def _verb(t,p):
    """What begins here and goes on in hiragana. 2: a verb, 公演|聞い|た and 公園|行|って. 1: a noun made of one, 指|切り and 自動|切り替え. 0: neither, 人工|知能|を"""
    w=next((w for w in t.words if w[0]==p),None)
    if not w:return 0
    word=t.text[w[0]:w[1]];more="" if w[1] in t.starts else _beside(t,w[1],True)
    ends=not re.match("[ぁ-ゖ]",more) or bool(_TAIL.fullmatch(more))
    if re.search("[ぁ-ゖ]",word):return 1 if ends and re.search("[いきぎしちにびみりえけげせてねべめれ]$",word) else 2
    return 0 if len(word)>1 or ends and not (more in ("って","ったら","で") and w[2]!=reading_of(word)) else 2

@functools.lru_cache(1000)
def _of_a_verb(before,after,a,b,c,d):
    """取|る -> 撮|る: one kanji of a verb is no word, nobody knows how it is said, and メモを取る stays as it is."""
    t=Text(after)
    w=next((w for w in t.words if w[0]<=c and w[1]>d),None)
    if w:return bool(re.match("[ぁ-ゖ]",after[d:]))
    more=_beside(t,d,True)
    return d not in t.starts and bool(re.fullmatch("[ぁ-ゖ]+",more)) and (not t.endings(d) or more=="って" and (after[c-1:c] in tuple("をにがとへ") or after[c:d] in _ROWS and before[a:b] in _ROWS and not nameable(after[c:d]))          # not 鈴|って
        or more=="ったら" and (after[c-1:c] in tuple("をにがは") or all(re.search("[るうつ行]",_ROWS.get(k,"")) for k in (before[a:b],after[c:d])))          # もし|直|ったら
        or more=="ら" and bool(re.match("らな[いかくけ]",after[d:])))          # 直|ら|ない, and not 彼|ら

def corrected(before,after,a,b,c,d,how=None):
    """Both sides grown by the same unchanged characters to the whole word."""
    x,y=max(0,a-20),max(0,c-20)         # Windows needs 0.1 s for 800 letters, and only the ones near by tell something
    return (how or _corrected)(before[x:b+20],after[y:d+20],a-x,b-x,c-y,d-y)

@functools.lru_cache(1000)
def _respelt(before,after,a,b,c,d):
    """宜|しく -> よろ|しく: the same word with fewer kanji, or with more. It is taken as a whole, one kanji with its ending: 頂|いた, 分か|り
    -> None if it is something else"""
    one,two=Text(before),Text(after)
    old,new=before[a:b],after[c:d]
    if not re.fullmatch("[一-龯々ぁ-ゖー]+",old+new) or bool(_KANJI.search(old))==bool(_KANJI.search(new)):return None
    t,x,y=(one,a,b) if _KANJI.search(old) else (two,c,d)
    words=[w for w in t.words if w[0]<y and w[1]>x]
    start,end=words[0][0],words[-1][1]
    # その|為, 誰|か, 良く|なる and 仕方|な(い) are one word for Windows.
    if re.match("[こそあど]の[一-龯々]",t.text[start:end]) and start+2<=x:start+=2
    rest=re.search("(?<=[誰何皆])(?:か|も)$|(?<=く)なる$|(?<=仕方)な$",t.text[start:end])
    if rest and start+rest.start()>=y:end=start+rest.start()
    if len(_KANJI.findall(old+new))==1:
        if nameable(old if t is one else new) and t.text[y:y+1] not in tuple("いしらかつうくれえる"):return None          # りん -> 鈴 in 舞りん. But 明|らか, 優|しい, 一|つ
        stem=end;helping=t is one and bool(re.match("て[見来行居置有]",t.text[max(0,start-1):]))          # 考えて|見|て
        for p,q,_ in t.words:           # 頂|い|た, 新|し|い
            more=t.text[p:q]
            if p==end and q-stem<4 and p not in t.starts and re.fullmatch("(?!ま[すしせ]|な[るっ])[ぁ-ゖ]+",more) and (more in ("し","い") or helping or not any(more in known for known in (TAIL,HEAD,_PARTICLES))):end=q
    elif not rest:
        end=next((q for p,q,_ in t.words if p==end and p not in t.starts and t.text[p:q] in ("い","く","かっ","しい","しく")),end)           # 可愛|い, 上手|く
    if t.text[start:end]=="御":            # 御|願|い
        for p,q,_ in t.words:
            if p==end and (_KANJI.match(t.text,p) or t.text[p:q] in ("い","れ","り","け")):end=q
    if re.search("(?<![ぁ-ゖ])[おご]$",t.text[:start]):start-=1           # お早う
    # 舞|りん is まいりん as a whole: what follows is no ending.
    if re.match("[ぁ-ゖー]",t.text[end:]) and _KANJI.match(t.text,end-1) and not _TAIL.match(t.text,end) and not _START.match(t.text,end):return None
    n,m=x-start,end-y
    if n>min(a,c) or before[a-n:a]!=after[c-n:c] or before[b:b+m]!=after[d:d+m]:return None
    a,b,c,d=a-n,b+m,c-n,d+m
    old,new=before[a:b],after[c:d]
    kana=new if t is one else old
    if t.said(start,end)!=sound(flat(reading_of(kana) if _KANJI.search(kana) else kana)[0]):return None
    # 見て|来た -> 見てきた says nothing of 人が|来た. Behind で it could be 車で|来た.
    if t is one and re.match("[見来行居置有]",old):
        if before[max(0,a-1):a]=="て":return "て"+old,"て"+new
        if before[max(0,a-1):a]=="で" and old[0]!="居":return "",""
    if t is two and old[:3]=="わかり" and old[3:] and new.endswith(old[3:]):old,new=old[:3],new[:3-len(old)]          # わかり|にくい
    more=next((before[b:b+k] for k in (3,2,1) if "いっしょ" not in (old,new) and len(before[b:b+k])==k and before[b:b+k]==after[d:d+k] and spelt(*((old,new) if t is two else (new,old)),before[b:b+k])),"")          # すみ|ません, いつ|も
    return old+more,new+more

@functools.lru_cache(1000)
def _corrected(before,after,a,b,c,d):
    one,two=Text(before),Text(after)
    def another(p,q,behind):
        """今日|みお: a word of its own. But 舞|りん is one name, and so is what Windows takes for one word."""
        words=_beside(one,p,behind),_beside(two,q,behind)
        return all(words) and any(len(w)>1 or w not in _NAMING or w in _AHEAD for w in words)
    # ルミナ42, ミナトLab and カモメ AI are one name each.
    mixed=re.search("[A-Za-z0-9Ａ-Ｚａ-ｚ０-９ ]",before[a:b]+after[c:d])
    def grows(ch,near):
        return (any(re.match(kind,ch) and re.match(kind,near) for kind in ("[A-Za-z0-9Ａ-Ｚａ-ｚ０-９]","[ァ-ヺーｦ-ﾟ]","[一-龯々]"))
                or bool(mixed and re.match(_SIGNLIKE,ch) and re.match(_SIGNLIKE+"| ",near)))
    def dotted(text,i):
        """co-pilot and node.js"""
        return bool(re.fullmatch("[A-Za-z][-.][A-Za-z]",text[max(0,i-1):i+2]))
    def grown(left,right,since):
        """left, right: another word on this side does not belong to it. since: neither does 今日"""
        p,q,u,v=a,b,c,d
        n=0
        while p and u and before[p-1]==after[u-1] and n<12:
            near=after[u] if u<v else before[p] if p<q else ""
            # The kanji in front of changed kana belongs to it: 舞|りん -> 舞|鈴.
            sign=_KANJI.match(after[u-1])
            if not (near and (grows(after[u-1],near) or sign and n<2) or dotted(before,p-1) and dotted(after,u-1) or dotted(before,p) and dotted(after,u)):break
            if sign and (left and another(p,u,False) or since and _beside(two,u,False) and _SINCE.search(before[:p])):break
            p,u,n=p-1,u-1,n+1
        while q<len(before) and v<len(after) and before[q]==after[v] and v>u and (grows(after[v],after[v-1]) or after[v]=="ー" and re.match("[ぁ-ゖ]",after[v-1]) or dotted(before,q) and dotted(after,v) or dotted(before,q-1) and dotted(after,v-1)):
            if _KANJI.match(after[v]):
                if right and (another(q,v,True) or _WITH.match(after,v)):break
                verb=max(_verb(one,q),_verb(two,v))
                if verb and (v-u>1 or verb>1 and nameable(after[u:v])):break          # 指 alone would say nothing of 指切り
            q,v=q+1,v+1
        return p,q,u,v
    p,q,u,v=grown(True,True,True)
    if plain(before[p:q]) or before[p:q] in COMMON and _KANJI.match(after,v):         # よう|日
        # 営業分 -> 営業部 and 人口知能 -> 人工知能 stay whole: nobody wants 部 for every 分. But 田中|公平|さん -> 航平
        new=after[u:v];person=nameable(new) or bool(_CALLED.match(after,v))
        beside=person and (_WITH.match(after,v) or (len(new)>1 or new in _NAME_ALONE) and _KANJI.match(after,v) and len(_beside(two,v,True))>1)          # 公平|遅刻(した)
        p,q,u,v=grown(person,bool(beside),len(new)>1 or nameable(new) or min(_verb(one,p),_verb(two,u))>1)          # 昨日|買った
    a,b,c,d=p,q,u,v
    # 二階|立て -> 二階建て: what is left of the noun in hiragana belongs to it.
    # Every question to Windows takes 3 ms, and none is needed for 舞里|に|聞く.
    if b-a>1 and d>c and _KANJI.match(before[b-1]) and _KANJI.match(after[d-1]) and before[b:b+1]==after[d:d+1] and re.match("(?![にをはがもでとのへや](?![ぁ-ゖ]))[ぁ-ゖ]",after[d:]):
        cut=[(w[1]-p,_verb(t,w[0])) for t,w,p in ((one,one.around(b),b),(two,two.around(d),d)) if w]
        m=max((n for n,_ in cut),default=0)
        if m and max(verb for _,verb in cut)<2 and before[b:b+m]==after[d:d+m] and re.fullmatch("[ぁ-ゖ]+",before[b:b+m]):b,d=b+m,d+m
    # The recogniser cuts anywhere: まい|りんです -> 舞|りんです is a rule for まいりん, not for まい.
    more=re.match("[ぁ-ゖ]*",after[d:])[0]
    if d>c and before[b:].startswith(more) and not _TAIL.match(before,b) and not _START.match(before,b):
        verb=_KANJI.match(before[b-1:b]) and _KANJI.match(after[d-1])          # 書|きません
        stop=next((i for i in range(len(more)) if more.startswith(_STOPS,i) or verb and more.startswith("ません",i)),len(more))
        word=_beside(one,b,True)            # みお|かわいい
        if 0<stop<=4 and not (len(word)>2 or word in COMMON or word in _KNOWN):b,d=b+stop,d+stop
    return before[a:b].strip(),after[c:d].strip()

_AMONG="とか|から|まで|より|って|など|[とやもかにのはがをへで・、]"
def _joined(old,new):
    """志保梨|や|澪|や|ニコ -> しほりん, みお, Nico: (how far apart they sound, [(old, new), ...]). None: it is one word, or nobody can tell"""
    if not re.search(f"[^ぁ-ゖー]|{_AMONG}",new[1:-1]):return None
    sure={(x,y) for x,y,_ in Text(old).words if re.fullmatch(_AMONG,old[x:y])}|{m.span() for m in re.finditer(f"(?<=[{_CONTENT}])(?:{_AMONG})(?=[{_CONTENT}])",old)}
    at=sorted((x,y) for x,y in sure|{m.span() for m in re.finditer(_AMONG,old)} if 0<x and y<len(old))
    def name(word):
        return kana_name(word) or bool(re.fullmatch(f"[{_CONTENT} ]+",word)) or len(word)>1 and nameable(word) and not re.search(f"(?:[{_CONTENT}]|さん|ちゃん|くん)(?:{_AMONG})[{_CONTENT}]",word)
    def apart(p,q,word):          # a particle inside of a name is no good sign: まいりん|や|ひ, 拓海|か|りこ
        return _apart(old[p:q],word)+2*sum(p<x and y<q for x,y in sure)+3*(not kana_name(word) and bool(re.search(f"(?:[{_CONTENT}]|..)(?:{_AMONG}).",word)))
    @functools.lru_cache(None)
    def best(x,u):
        """What is left from here, in both: (how far apart, how many words, the words)"""
        one,two=old[x:],new[u:];ways=[]
        if name(two):ways.append((apart(x,len(old),two),-1,((one,two),)))
        for p,q in at:
            for m in re.finditer(re.escape(old[p:q]),new) if p>x else ():
                if m.start()>u and m.end()<len(new) and name(new[u:m.start()]):
                    rest=best(q,m.end())
                    if rest:ways.append((rest[0]+apart(x,p,new[u:m.start()])+((p,q) not in sure),rest[1]-1,((old[x:p],new[u:m.start()]),*rest[2])))
        return min(ways) if ways else None
    found=best(0,0)
    pairs=[(one,two) for one,two in found[2] if one!=two] if found else []
    if pairs and in_kana(old)!=in_kana(new) and re.fullmatch("[^の]+の[^の]+",new) and not any(_apart(*pair) if in_kana(new) else _apart(*pair[::-1]) for pair in pairs):return None          # 高根の花
    if len(pairs)<2 or {one for one,_ in pairs}&{two for _,two in pairs} or any(re.fullmatch("[ぁ-ゖー]+",one+two) and not _kana_for(one,two) for one,two in pairs):return None          # みおとりん -> りんとみお
    return found[0],list(found[2])

@functools.lru_cache(1000)
def _apart(old,new):
    """How far two words sound apart. How Luiz is said nobody knows."""
    meant=reading_of(new);ways=[""]
    if not meant:return 0
    for part,kana,_ in reader.words(old) or ((old,old,True),):ways=[way+x for way in ways for x in dict.fromkeys((kana,*(name_readings(part)[:12] if len(part)>1 else _IN_NAMES.get(part,()))))][:60]
    return min(distance(hiragana(way),meant) for way in ways)

def _several(before,after,a,b,c,d):
    """The names in this change, one by one. An end in hiragana may have to grow first: 舞凛や|日|な -> まいりんや|ひ|な"""
    if d-c<4 and b-a<4 or b-a>40:return []
    x=max(0,c-20);text=Text(after[x:d+20])
    found=[(way[0]+2*(way[1][0][1]==after[c:c+len(way[1][0][1])] and not _free(text,c-x)),way[1],0) for way in [_joined(*corrected(before,after,a,b,c,d))] if way]          # まい|林と美緒
    left=len(os.path.commonprefix([before[max(0,a-3):a][::-1],after[max(0,c-3):c][::-1]]));right=len(os.path.commonprefix([before[b:b+4],after[d:d+4]]))
    for n,m in ((n,m) for n in range(left+1) for m in range(right+1) if n+m and re.fullmatch("[ぁ-ゖー]*",after[c-n:c]+after[d:d+m])):
        cut=any(i and j<len(text) and re.fullmatch("[一-龯々]{2}|[ァ-ヺー]{2}|[A-Za-z0-9]{2}",text[i-1:i+1]) for text,i,j in ((before,a-n,a-n),(after,c-n,c-n),(before,b+m,b+m),(after,d+m,d+m)))          # 人|工と知|能
        if not cut and (d+m==len(after) or not re.match("[ぁ-ゖー]",after[d+m]) or _TAIL.match(after,d+m)) and _free(text,c-n-x):
            way=_joined(before[a-n:b+m],after[c-n:d+m])
            if way:found.append((*way,n+m))
    names=list(min(found,key=lambda way:(way[0],way[2]))[1]) if found else []
    if names and all(len(word)>1 and word[-1]=="と" for word in names[-1]):
        heard=Text(before[max(0,a-20):b+20]);at=heard.around(b+1-max(0,a-20))
        if at and heard.text[slice(*at)] in ("とか","とも","とは","との"):names[-1]=tuple(word[:-1] for word in names[-1])          # 美緒や遥|とか
    return names

# Everyday words that sound like names: しば|らく, そのう|ち, さい|きん
_JUST=set("ほぼ やや ごく つい いざ ふと けさ ゆうべ たまに たまたま しばらく ひとしきり まもなく あまり あんまり いちおう いちにち そのうち そのうえ さいきん こんしゅう らいしゅう ほんとう となり いいえ しましょう ましょう なさい くれた くれてる "
          "あいさつ あつまり あつまる あまい あかるい かわいい かわいく やすい ちかい まずい まるい ゆるい かいしゃ かいとう くすり けいけん けんとう けんさく こうかん こじん しかた しゃしん しゅうかん しゅるい しょるい しんぶん "
          "せつめい たいせつ てつづき とけい なまえ ふたり ぶんしょ まとめ もんだい りかい りゆう りょうかい りょうり れんしゅう れんらく わかり".split())
def _free(t,p):
    """A name can begin here: みおや|まいりん and ようやく|まいりん, but not まい|りん"""
    if not re.search("[ぁ-ゖー]$",t.text[:p]):return True
    def known(word):return word in HEAD or word in _KNOWN or word in COMMON or word in _JUST
    def whole(q):
        word=_beside(t,q,False)
        return len(word)>1 and (known(word) or len(word)>2 and q in t.starts and not kana_name(word))
    if whole(p) or any(t.text[:p].endswith(word) and (p==len(word) or t.border(p-len(word))) for word in HEAD if len(word)>2):return True          # えっ|と
    m=re.search(f"(?:{_AMONG})$",t.text[:p])
    if not m or not re.search(r"\w$",t.text[:m.start()]):return False          # も|しも
    if m.end()-m.start()==1 and t.text[max(0,p-2):p] in _UNITS and _free(t,p-2):return False          # みおや|まい|りん
    kana=re.search("[ぁ-ゖー]*$",t.text[:m.start()])[0]
    return not kana or whole(m.start()) or any(kana_name(kana[i:]) or known(kana[i:]) for i in range(max(0,len(kana)-7),len(kana)-1))

def _everyday(word,front=""):
    """Hiragana that is no name: ここ|は, し|ました, and の|ほう behind another word"""
    return (word in COMMON or word in _KNOWN or word in HEAD or word in _JUST or bool(re.search("(?:ま(?:す|した|せん)|です|でした|ない|たい|する|した|して|った|って|れる)$",word))
        or any(_TAIL.fullmatch(word,i) for i in range(2,len(word))) or bool(re.search(r"[^\Wはがをもや]$",front) and re.match("[はがをにともへでのかよ]|しか|だけ|など",word)))

_ENDING=re.compile("[てたでだ](?:[るたてらり]|い[るたて])?|[るれ]ば?|ない|なく|なかった|ろ|よう|ちゃ[うった]*")
def _kana_for(old,new):
    """A name in hiragana that was heard as other hiragana: いりん -> まいりん. Not so ここは -> そこは or りん -> まいりん, who is somebody else"""
    same=len(os.path.commonprefix([old,new]))
    if same and all(_ENDING.fullmatch(word,same) or word==old[:same] and word[-1] in "てたでだ" for word in (old,new)):return False          # くれ|て -> くれ|た, くれて -> くれて|る
    return not (len(old)<2 or distance(old,new)*2>max(len(old),len(new)) or _everyday(old) or _everyday(new) or old in _UNITS and (new.startswith(old) or new.endswith(old)))

def _in_a_name(before,after,a,b,c,d):
    """いりん -> まいりん, 美お -> みお, まい|林 -> まいりん: (a,b,c,d) of the name in hiragana that the change belongs to.
    None: an ending was changed, or it is another word"""
    if not re.fullmatch("[ぁ-ゖー]*",after[c:d]):return None
    left=re.search("[ぁ-ゖー]*$",after[max(0,c-8):c])[0];right=re.match("[ぁ-ゖー]*",after[d:d+8])[0]
    left=len(os.path.commonprefix([left[::-1],before[:a][::-1][:8]]));right=len(os.path.commonprefix([right,before[b:b+8]]))
    kana=re.fullmatch("[ぁ-ゖー]*",before[a:b])
    x,y=max(0,c-20),max(0,a-20);text,heard=Text(after[x:d+20]),Text(before[y:b+20])
    if kana and not left+right or not kana and d-c>1 and nameable(after[c:d]) and not kana_name(after[c:d]) and _free(text,c-x) and _TAIL.match(after,d):return None          # 莉子|と -> りこ|と
    for n,m in sorted(((n,m) for n in range(left+1) for m in range(right+1)),key=sum):
        old,new=before[a-n:b+m],after[c-n:d+m]
        if after[d+m-1:d+m+1]=="ぴー" or after.startswith("にゃん",d+m) or after.startswith("たくさん",c-n) or not kana_name(new) or not re.search(r"\w",old) or a==b and not n+m or c==d and not (n and m) or not _free(text,c-n-x):continue
        if any(re.fullmatch("[一-龯々]{2}",before[max(0,z-1):z+1]) and not heard.border(z-y) for z in (a-n,b+m)):continue          # 家|中 -> 家じゅう
        if n and _KANJI.search(before[max(0,a-n-1):a-n]) and re.match("[うくぐすつぬぶむるいたてだで]",before[a-1:a]) and a-n-y not in heard.starts:continue          # 話|した|文 -> 話したぶん
        head,rest=new[:n],(old[n:],new[n:])
        here=not n and len(new)>2 and any(p==c-x and q>p+1 for p,q,_ in text.words)          # 昨日|かおりん, although か is a particle
        if _everyday(new,"" if here else after[:c-n]) or (re.fullmatch("[ぁ-ゖー]+",old) and not _kana_for(old,new)) or same_word(old,new) and not nameable(old):continue          # 二人|切り -> きり
        same=len(os.path.commonprefix([old,new]))          # みお|で -> みお|まで
        if kana and same>1 and any(len(word)>same and tail and tail[0][0]!="ん" and tail.end()>=p+len(word) for word,p,tail in ((old,a-n,_TAIL.match(before,a-n+same)),(new,c-n,_TAIL.match(after,c-n+same)))):continue
        # みお|は -> みお|が, その|みお
        if n>1 and kana_name(head) and all(not r or _TAIL.fullmatch(r) or _START.fullmatch(r) for r in rest):continue
        if m>1 and kana_name(new[len(new)-m:]) and any(len(r)>1 and (r in _KNOWN or r in COMMON or r in HEAD) for r in (old[:len(old)-m],new[:len(new)-m])):continue
        if (c-n-x,d+m-x) in {span[:2] for span in Rules([f"name\t{new}\t{new}\n"]).places(text)[1]} or (
                (heard.border(a-n-y) or after[c-n-1:c-n] in tuple("とやもか") or not re.match("[ぁ-ゖー]",old)) and (_TAIL.match(after,d+m) or not re.match("[ぁ-ゖー]",after[d+m:]))):return a-n,b+m,c-n,d+m          # 舞凛や|日な|に
    return None

_SMALL_WORD="(には|では|とは|にも|でも|とも|への|との|から|まで|より|って|とか|[はがをにもとのでへや])"
_IN_FRONT=f"(、|{_SMALL_WORD[1:-1]})"
_BEHIND=f"(、|(?:{_SMALL_WORD[1:-1]})、?)"          # 美緒|、 -> みお|は
def _pet_name(word):
    """いのりん, ともちん: what stands before りん is in no list, and a particle behind it is not the end of a name"""
    return kana_name(word) or bool(re.fullmatch("[ぁ-ゖ]{1,4}(?:りん|ぴょん|にゃん|ぽん|っち|みん|ちん)",word))
def _begins(word,name):
    """ちな for 千夏 and ちづ for 千鶴: a nickname is how the name begins"""
    return len(word)>1 and any(way.startswith(word.replace("づ","ず").replace("ぢ","じ")) for way in name_readings(name))

def _without_particles(before,after,a,b,c,d):
    """ルイス|は -> Luiz|を: the particle was changed as well, and it belongs to neither word"""
    if not re.search("[^ぁ-ゖー、]",before[a:b]+after[c:d]) or not any(re.search(f"^{_IN_FRONT}.|.{_BEHIND}$",word) for word in (before[a:b],after[c:d])):return a,b,c,d
    def alone(text,p,q):
        """Where the word begins and ends without them"""
        z=max(0,p-20);words=[(z+i,z+j) for i,j,_ in Text(text[z:q+20]).words]
        def its_own(name,near,x,y,beside,whole):          # 特|に is one word. に|は is one too, and so is りんと. But 参り|に are two
            if text[x]=="、":return True
            if not _pet_name(name) and re.match("[ぁ-ゖー、。 ]",near) and not (_KANJI.search(name) and whole in words):return False
            return (any(i==x and (j in (y,y-(text[y-1]=="、")) or j>y and re.fullmatch(_SMALL_WORD,text[x:j])) for i,j in words)
                or kana_name(name) and not re.match("[ぁ-ゖー]",beside))
        first=re.fullmatch(_IN_FRONT+"(.+)",text[p:q])
        if first and its_own(first[2],first[2][0],p,q-len(first[2]),text[max(0,p-1):p],(q-len(first[2]),q)):p=q-len(first[2])
        last=re.fullmatch("(.+?)"+_BEHIND,text[p:q])
        return (p,p+last.start(2)) if last and its_own(last[1],last[1].rstrip("ー")[-1:],p+last.start(2),q,text[q:q+1],(p,p+last.start(2))) else (p,q)
    (p,q),(u,v)=alone(before,a,b),alone(after,c,d)
    def by_sound(text,p,q,meant,front,behind,else_):
        """はやと|は -> 隼人|が, いりん|に -> 舞鈴|が, 陸斗|に -> りくと|も: how the other one is said tells where a name in hiragana ends"""
        def off(word):return min([_apart(word,meant)]+[distance(word,way) for way in name_readings(meant) if re.fullmatch("[ぁ-ゖー]+",word)])
        whole=off(text[p:q])
        spans=[(0 if (i>p,j<q)==(front,behind) and _begins(text[i:j],meant) else off(text[i:j]),i-j,i,j) for i in range(p,q) for j in range(i+1,q+1) if j-i<q-p and (i==p or re.fullmatch(_IN_FRONT,text[p:i])) and (j==q or re.fullmatch(_BEHIND,text[j:q]))]
        spans=[x for x in spans if (0<x[0]<=whole and x[0]*3<=-x[1] or x[0]==0<whole if (x[2]>p,x[3]<q)==(front,behind) else x[0]==0<whole and x[1]<-1)]          # not ものお|も -> 物思, and not が|つ -> 月
        return min(spans)[2:] if spans else (p,q) if whole<off(text[slice(*else_)]) else else_
    if re.fullmatch("[ぁ-ゖー、]+",after[c:d]):u,v=by_sound(after,c,d,before[p:q],p>a,q<b,(u,v))
    if (p,q)==(a,b) or re.fullmatch("[ぁ-ゖー、]+",before[a:b]):p,q=by_sound(before,a,b,after[u:v],u>c,v<d,(a,b))
    for cut,left,way in ((p>a,u>c,_IN_FRONT+"[ぁ-ゖー]+"),(q<b,v<d,"[ぁ-ゖー]+"+_BEHIND)):          # 市場|、 -> いちばは: nobody can tell where it ends
        one,two=(after[u:v],before[p:q]) if cut else (before[p:q],after[u:v])
        if cut!=left and re.fullmatch(way,one) and _apart(one,two) and not _begins(one,two):return a,b,c,d
    if before[a:p]==after[c:u]:p,u=a,c
    if before[q:b]==after[v:d]:q,v=b,d
    if (p,q,u,v)==(a,b,c,d) or p>=q or u>=v:return a,b,c,d
    near,far=_apart(before[p:q],after[u:v]),_apart(before[a:b],after[c:d])
    return (p,q,u,v) if near<far or (p>a)==(u>c) and (q<b)==(v<d) else (a,b,c,d)          # not 今日と -> 京都, and not ジェミには -> Geminiは

def _names_only(before,after,names,a,b,c,d):
    """カナデとサクヤ|と -> かなでと朔也|は: the same for the first and the last one of several names"""
    names=list(names)
    for i,x,y in ((0,before.find(names[0][0],max(0,a-4)),after.find(names[0][1],max(0,c-4))),(-1,before.rfind(names[-1][0],0,b+5),after.rfind(names[-1][1],0,d+5))):
        if min(x,y)<0:continue
        old,new=names[i];p,q,u,v=_without_particles(before,after,x,x+len(old),y,y+len(new))
        ends=[re.fullmatch("(.+?)"+_BEHIND,word) for word in (old,new)]
        if i and all(ends) and ends[0][2]!=ends[1][2] and not _apart(ends[0][1],ends[1][1]):names[i]=ends[0][1],ends[1][1]          # 志保りん|は -> しほりん|も
        else:names[i]=(before[x:q],after[y:v]) if i else (before[p:x+len(old)],after[u:y+len(new)])
    return names

def _one_name(before,after,steps):
    """参|り -> まい|り|ん: two changes, and one name in hiragana. So are 里美|と -> さ|と|みが, but not 美緒|の -> みお|のに"""
    def said(one,two,far):
        if not re.search("[^ぁ-ゖー]",one) or far and not (kana_name(two) and (far*2<=len(two) or not re.search("[ぁ-ゖ]",one)) or far*3<=len(two) and re.search("(?:ん|っち|ぴー?)$",two)):return False          # 祈り -> いのりん, not 少し -> しばらく
        end=next((n for n in range(1,min(len(one),len(two))) if one[-n:]==two[-n:] and re.fullmatch(_BEHIND,one[-n:])),0)
        return not end or not _pet_name(two[:-end]) and _apart(one[:-end],two[:-end])>far          # not 里民に|は -> さとみんに|も
    def cuts(text,p,q):return [q]+[z for z in range(q-1,p,-1) if re.fullmatch(f"(?:さん|ちゃん|くん|さま)?{_BEHIND}|さん|ちゃん|くん|さま",text[z:q])]          # 参り|に -> まいりん|が, まいりん|さんが
    out=[]
    for step in steps:
        if step[0]!="equal" and len(out)>1 and out[-1][0]=="equal" and out[-2][0]!="equal":
            _,a,m,c,x=out[-2];_,n,b,y,d=step;pet=before[m:n] in ("りん","ちん","みん","ぽん","っち","ぴー")          # 赤|りん|に -> あか|りん|が
            first=[re.match(_IN_FRONT,word) for word in (before[a:b],after[c:d])]          # 、|参り -> は|まいりん
            starts=[(a,c)]+([(a+first[0].end(),c+first[1].end())] if all(first) and c+first[1].end()<=x else [])
            ways=[]
            for p,u in starts:
                both=cuts(before,p,b),cuts(after,u,d)
                for q in both[0]:
                    for v in both[1]:
                        if v<y or q>p+8 or not re.fullmatch("[ぁ-ゖー]{2,9}",after[u:v]):continue          # not 雪林|と萌え -> ゆきりん|ともえ
                        far=_apart(before[p:q],after[u:v]);one=(q<b)!=(v<d) and len(both[q<b])>1          # the other one has a particle as well
                        if not one and (_in_a_name(before,after,p,q,u,v) or p>a and (q,v)==(b,d) and nameable(before[p:q]) and not far):ways.append((one,far,("replace",p,q,u,v)))          # は|陽翔 -> 、|はると
                        elif (pet or y-x==1) and not re.search("[^ぁ-ゖー、]",before[n:b]) and said(before[p:q],after[u:v],far) and (pet or c==x or _apart(before[a:m],after[c:x])):ways.append((one,far,("name",p,q,u,v)))
            if ways:
                out[-2:]=[min(ways,key=lambda way:(*way[:2],way[2][2]+way[2][4]))[2]]
                continue
        out.append(tuple(step))
    return out

def one_by_one(old,new):
    """Several words were corrected in one go: take them apart at the particles they share."""
    best=None
    for m in re.finditer("|".join(_JOINS),new):
        if not m.start() or m.end()==len(new):continue
        if not (re.match(f"[{_CONTENT}]",new[m.start()-1]) and re.match(f"[{_CONTENT}]",new[m.end()])):continue
        at=old.find(m[0],1)
        while 0<at<len(old)-len(m[0]):
            one,two=at/m.start(),(len(old)-at-len(m[0]))/(len(new)-m.end())
            score=max(one,two)/min(one,two)
            if best is None or score<best[0]:best=(score,at,at+len(m[0]),m.start(),m.end())
            at=old.find(m[0],at+1)
    if best is None:return [(old,new)]
    _,a,b,c,d=best
    return one_by_one(old[:a],new[:c])+one_by_one(old[b:],new[d:])

def corrections(before,after):
    """The words that the user corrected: [(heard, written)]. Changes of grammar are no words."""
    from difflib import SequenceMatcher
    one,two=([s.strip() for s in re.findall(r"[^。！？!?\n]*[。！？!?\n]+|[^。！？!?\n]+$",text)] for text in (before,after))
    out=[]
    steps=SequenceMatcher(None,one,two,autojunk=False).get_opcodes()
    differ=[i for i,(x,y) in enumerate(zip(one,two)) if x!=y] if len(one)==len(two) else ()
    if len(differ)==1:steps=[("replace",differ[0],differ[0]+1,differ[0],differ[0]+1)]          # the first one of two equal sentences
    for tag,a,b,c,d in steps:
        if tag!="replace":continue
        # Never so much at once that the window would stop for it.
        for old,new in _side_by_side(one[a:b],two[c:d]):
            out+=[p for p in _changed(old[:1500],new[:1500]) if p not in out]
    return out

def _side_by_side(one,two):
    """Which sentence became which one. Others were added, taken away, joined or cut."""
    one,two,ends=list(one),list(two),([],[])
    for at,found in zip((0,-1),ends):
        while one and two and len(one)!=len(two) and _alike(one[at],two[at]):found.append((one.pop(at),two.pop(at)))
    if one and two:ends[0].extend(zip(one,two) if len(one)==len(two) else [(" ".join(one),"".join(two))])
    return ends[0]+ends[1][::-1]

@functools.lru_cache(1000)
def _alike(one,two):
    from difflib import SequenceMatcher
    return max(len(one),len(two))<=1.4*min(len(one),len(two))+3 and SequenceMatcher(None,one,two,autojunk=False).ratio()>=0.6

@functools.lru_cache(300)
def _changed(before,after):
    """美咲|さん -> みさき|ちゃん: only the name is a word. Not so in 夏さん -> なっちゃん, and 皆さん -> みなさま is not みなさん"""
    one,two=(re.findall("さん|ちゃん|くん|さま",text) for text in (before,after))
    if len(one)==len(two) and one!=two:
        rest=iter(one);same=re.sub("(っ?)(さん|ちゃん|くん|さま)",lambda m:(next(rest),m[0])[1] if m[1] else next(rest),after)
        found=_compared(before,same)
        if all(new in after for _,new in found):return found
    return _compared(before,after)

def _compared(before,after):
    from difflib import SequenceMatcher
    compared=SequenceMatcher(None,before,after,autojunk=False)
    if min(len(before),len(after))>=16 and compared.ratio()<0.35:
        # A long name in katakana -> the same name in letters, and the sentence is still the same.
        rest=[re.sub("[ァ-ヺーA-Za-z0-9 ]+","",text) for text in (before,after)]
        if min(map(len,rest))<4 or SequenceMatcher(None,*rest,autojunk=False).ratio()<0.5:return []      # another sentence
    # From the first change to the last one: are these names that stand side by side?
    first=len(os.path.commonprefix([before,after]));last=min(len(os.path.commonprefix([before[::-1],after[::-1]])),min(len(before),len(after))-first)
    region=[first,len(before)-last,first,len(after)-last]
    several=_several(before,after,*region) if region[1]-region[0]<=40 else []
    found=_block_by_block(before,after,compared.get_opcodes())
    if not several:
        if region[1]-region[0]<13 and len(found)<2 and not (found and not _apart(*found[0])):          # それが|美緒に -> それは|みおが
            a,b,c,d=_without_particles(before,after,*region);pair=before[a:b],after[c:d]
            # 花|火を is no 花. But 今日|日なが is 日な
            if b<region[1] and (not re.search("[一-龯々ァ-ヺー]$",before[:a]) or _helps(before[max(0,a-20):b+20],*pair)) and re.fullmatch("[ぁ-ゖー]{2,9}",pair[1]) and re.search("[^ぁ-ゖー]",pair[0]) and (kana_name(pair[1]) or nameable(pair[0])) and not _apart(*pair):return [pair]
        return found
    # 個人 -> こじん is better than 個人データ -> こじんデータ. But ま|い|りん and み|お are pieces of names.
    named=_block_by_block(before,after,(),region,several)
    def within(small,big):return any(big[1]==big[0][:m.start()]+small[1]+big[0][m.end():] for m in re.finditer(re.escape(small[0]),big[0]))
    same=[[pair for pair in found if pair==name or not _pet_name(name[1]) and (within(pair,name) or within(name,pair))] for name in named]
    return found if all(len(pairs)==1 for pairs in same) and len({pair for pairs in same for pair in pairs})==len(named) else named

def _block_by_block(before,after,steps,region=(),several=()):
    blocks=[region] if several else [];grown={}          # the changes that were made longer, to a whole name
    for tag,a,b,c,d in _one_name(before,after,steps):
        if tag=="replace":a,b,c,d=_without_particles(before,after,a,b,c,d)
        # 美緒 -> みお|さん: さん was not heard and does not belong to the word, or みおさんさん comes out. Not so 皆 -> みなさん
        called=tag=="replace" and re.fullmatch("(.*[^お]|..+)(?:さん|ちゃん|くん|さま)",after[c:d])
        if called and (any(nameable(after[max(0,c-k):c]+called[1]) for k in range(3)) if _KANJI.match(called[1]) else nameable(before[a:b]) and re.search("[^ぁ-ゖー]",before[a:b])) and _apart(before[a:b],called[1])<_apart(before[a:b],after[c:d]):d=c+called.end(1)
        if tag=="name":
            grown[c,d]=True;blocks.append([a,b,c,d])
            continue
        pet=tag=="replace" and after[d-1:d]=="っ" and re.match("ちゃん|くん",after[d:])
        if pet and before.startswith(pet[0],b) and _KANJI.match(before,b-1) and not re.search("[、。]",before[a:b]):          # 夏|ちゃん -> なっ|ちゃん
            b+=len(pet[0]);d+=len(pet[0]);grown[c,d]=True;blocks.append([a,b,c,d])
            continue
        # A changed ending is grammar, and what was only taken away is no word. A blank inside of a name is.
        blank=not (before[a:b]+after[c:d]).strip(" ") and a and b<len(before) and all(re.match(_SIGNLIKE,ch) for ch in (before[a-1],before[b]))
        inside=(c==d and any(re.match(kind+"{2}",before[i-1:i+1]) for i in (a,b) if 0<i<len(before) for kind in ("[ァ-ヺー]","[A-Za-z]"))       # ハルコス
                or a==b and after[c:d]=="ー" and bool(re.match("[ァ-ヺ]",after[c-1:c]))         # カテゴリ -> カテゴリー
                or before[a:b]+after[c:d]=="-" and all(re.fullmatch("[A-Za-z]-?[A-Za-z]",text[max(0,x-1):y+1]) for text,x,y in ((before,a,b),(after,c,d))))          # co-pilot -> copilot
        if tag=="equal":continue
        name=_in_a_name(before,after,a,b,c,d)
        if name:
            grown[name[2:]]=name!=(a,b,c,d)
            a,b,c,d=name
        elif not blank and not inside and (not after[c:d].strip() or re.fullmatch("[ぁ-ゖー、。 ]*",before[a:b]+after[c:d])):continue
        gap=before[blocks[-1][1]:a] if blocks else ""
        if blocks and (len(gap)<=2 and not re.search(r"[\s、。]",gap) or re.fullmatch("[A-Za-z0-9]+",gap)):
            blocks[-1]=[min(blocks[-1][0],a),max(blocks[-1][1],b),min(blocks[-1][2],c),max(blocks[-1][3],d)]
        else:blocks.append([a,b,c,d])
    out=[]
    for block in blocks:
        names=several or _several(before,after,*block)          # 舞りんと美緒 -> まいりんとみお is not one word that is spelt another way
        if names:names=_names_only(before,after,names,*block)
        c,d=block[2:]
        whole=grown.get((c,d)) and (re.search("(?:っち|っちゃん|っくん|ぴょん|にゃん|ぽん)$",after[c:d]) or Text(after[max(0,c-20):d+20]).border(d-max(0,c-20)))          # なつみん|か美緒, and not 夏みんか. But なつまつ|り
        same=() if names or whole else corrected(before,after,*block,_respelt)
        if same:
            kana=same[0] if in_kana(same[0]) else same[1]
            if 1<len(kana)<=24 and (not _TAIL.fullmatch(kana) or spelt(*same) or spelt(*same[::-1])):          # not お疲れさま -> お疲れ様
                same=_in_full(before,after,*same,*block)
                if same and same not in out:out.append(same)
            continue
        pair=before[block[0]:block[1]],after[block[2]:block[3]]
        if not names and tuple(block[2:]) in grown and (grown[tuple(block[2:])] or not re.search("[一-龯々ァ-ヺー]$",before[:block[0]])
                or re.search("[一-龯々][ぁ-ゖ]$",pair[0]) and Text(before[max(0,block[0]-20):block[1]+20]).border(min(20,block[0])) or _helps(before[max(0,block[0]-20):block[1]+20],*pair)):          # まい林 -> まいりん, as a whole. But 今週|中 -> 今週じゅう
            if pair[0]!=pair[1] and len(pair[0])<=24 and not re.search(r"[\t\r\n|、。]",pair[0]) and re.search(r"\w",pair[0]) and pair not in out:out.append(pair)
            continue
        at=block[0]
        for old,new in names or one_by_one(*corrected(before,after,*block)):
            if names:at=max(at,before.find(old,at));part=old!=new and re.search("[一-龯々ァ-ヺー]$",before[:at]) and not _helps(before[max(0,at-20):at+len(old)+20],old,new);at+=len(old)          # 相手|側|を確認 -> 相手がわを
            also="もはがをにとやのへで"+"か"*before[:at-len(old)].endswith("と")
            end=re.fullmatch("(.+?)"+_BEHIND,new) if names else None
            if end and _pet_name(end[1]) and old.endswith(end[2]) and len(old)>len(end[2]):old,new=old[:-len(end[2])],end[1]
            if names and len(old)>1 and old[0]==new[:1] and old[0] in also and not kana_name(new) and _pet_name(new[1:]):old,new=old[1:],new[1:]          # も|友ちん
            if names and _pet_name(new) and old and old!=new and not part and len(old)<=24 and not re.search(r"[\t\r\n|、。]",old):
                if (old,new) not in out:out.append((old,new))
                continue
            # A particle at the end belongs to the sentence, りん in まいりん -> 舞りん to the word.
            shared=os.path.commonprefix([old[::-1],new[::-1]])[::-1]
            shared=re.search("[ぁ-ゖ]*$",shared)[0]
            cut=next((i for i in range(len(shared)) if shared.startswith(_STOPS,i)),None)
            if cut is not None and not re.search("[一-龯々]{2}て$",old):old,new=old[:len(old)-len(shared)+cut],new[:len(new)-len(shared)+cut]
            old,new=_bare(before,old,new)
            rest=_COUNT.sub("",old)
            if rest==_COUNT.sub("",new)!=old and not re.search(_SIGNLIKE,rest):continue         # 三時 -> 四時. But ルミナ42 -> ルミナ43
            while old and new and old[0]==new[0] and re.match("[ぁ-ゖ]",old[0]) and len(new)>1:old,new=old[1:],new[1:]
            if (not old or not new or old==new or old==new*2 or new==old*2 or len(old)>24 or len(new)>24 or "、" in new or old[-1]=="、" or re.search(r"[\t\r\n|。]",old+new)
                    or not re.search(r"\w",old) or not re.search(r"\w",new)
                    or re.fullmatch("[ぁ-ゖー]*",old) and (re.fullmatch("[ぁ-ゖー]*",new) or len(old)<2 or _TAIL.fullmatch(old))        # お疲れさま -> お疲れ様
                    or re.fullmatch("[A-Za-z0-9０-９一二三四五六七八九十百千万億]",new) or re.fullmatch("[0-9０-９]+",new) or re.fullmatch("[0-9０-９]+",old)):
                continue
            verb=all(re.fullmatch("[一-龯々][っん]?",word) for word in (old,new)) and (len(old)+len(new)>2 or corrected(before,after,*block,_of_a_verb))          # 送っ|た -> 贈っ|た
            pair=_in_full(before,after,old,new,*block,not verb)
            if pair and pair not in out:out.append(pair)
    return out

@functools.lru_cache(1000)
def _helps(text,old,new):
    """The same sentence would come out right the next time."""
    readings=likely_reading(old,new)
    if not readings:return True          # only the user knows how it is said
    return Rules(add_word([],[*readings.split("、"),*spelling(old,[],new)],new,False)).apply(text,(),True)[0].count(new)>text.count(new)

_BEFORE_THESE="[うくぐすつぬぶむる](?:こと?|つ(?:もり?)?|べき?|まえ?|ほう?|けど?|けれど?|くらい?|ぐらい?|ん(?:だ(?:って?)?|じゃ?|で)?)"
_VERBAL=re.compile("[一-龯々](?:[ぁ-ゖ]{0,3}|[ぁ-ゖ]{0,2}"+_BEFORE_THESE+"|"+_MORE+")")
_ENDS_WITH=re.compile("[、。！？!? がをにはものとへかねよなや]|から|ので|のに|けど|まで|です|だ|でし|でした|だった|なら|って|より|など|さん|ちゃん|くん|さま|たち|だけ|しか")
# Verbs that are said in two ways, and Windows takes one: 席が|開いた is あいた and ひらいた.
_ALSO={w[0]:w[2:].split("/") for w in "値=ち/ね 命=めい 様=よう 名=めい 行=い/おこな 開=あ/ひら 空=あ/す 明=あ 止=や/と 入=い/はい 通=かよ/とお 降=お/ふ 冷=ひ/さ 描=か/えが 弾=はず/ひ 滑=なめ/すべ 潜=ひそ/もぐ 注=そそ/つ 焦=あせ/こ 避=よ/さ 覚=さ/おぼ 映=は/うつ 栄=は/さか 着=き/つ 治=おさ/なお 下=お/さ/くだ 上=のぼ/あ 汚=けが/よご 怒=いか/おこ 抱=いだ/だ/かか 埋=うず/う 生=う/い 断=た/ことわ 絶=た 好=す/この 脅=おど/おびや 占=し/うらな 建=た 経=た/へ".split()}
def ways_of(word):
    """How it is said: 母が行って is ははがおこなって for Windows, and ははがいって"""
    ways=[""]
    for part,kana,_ in reader.words(word) or ((word,word,True),):
        ways=[way+x for way in ways for x in dict.fromkeys((kana,*(k+part[1:] for k in _ALSO.get(part[0],()) if re.fullmatch("[ぁ-ゖ]*",part[1:]) and _KANJI.match(part))))][:12]
    return ways

_CONJUGATED=re.compile("[いきぎしじちにびみりえけげせてねべめれ](?:る|た(?![ちにが])|て|れば|な[いかくきけ]|ま[すしせ]|よう|ながら|そう(?=[だでな、。]|$)|ず(?!っと|つ|い)|ちゃ(?!ん)|とこう|とく(?=[よねとか、。]|$)|たが[るっら]|られ|させ|(?:づら|にく|やす)[いくか]|すぎ[るたて]|始め|続け|終わ|終え)|[えけげせねべめれ][ばろ]"
    "|[わらかがさたなばま](?:な[いかくきけ]|ず(?!っと|つ|い)|れ[るたてばな]|せ[るたてばな]|る|った|り(?:ま[すしせ]|た[いくか]|そう|ながら|始め|続け))|[おこごそとどのばぼもよろ][さしすせそ]|[うくぐすつぬぶむる](?:こと|つもり|べき|まえ|ほう|けど|けれど|くらい|ぐらい|んだ|んじゃ|んで)")
def _in_full(before,after,old,new,a,b,c,d,alone=True):
    """縫い|芽 -> 縫い目: 芽 alone is not changed, it could be meant. The whole word is, and so is 薬が|聞く for 薬が効く.
    None: whatever would be registered, the same sentence would come out wrong again, or it was no mistake: 右 -> 左. alone: it can stand for itself"""
    x,y=max(0,a-20),max(0,c-20)
    one,two=Text(before[x:b+20]),Text(after[y:d+20])
    s,t=one.text,two.text
    p,u=s.find(old,max(0,a-x-len(old)+(a<b))),t.find(new,max(0,c-y-len(new)+(c<d)))          # 井|上 -> 井ノ|上
    if min(p,u)<0:return (old,new) if alone else None
    front=len(os.path.commonprefix([old,new]))
    if front and same_word(old[front:],new[front:]) and not respelt(old[front:],new[front:]) and _helps(s,old[front:],new[front:]):return old[front:],new[front:]          # 三時|頃 -> ごろ
    # Said alike and written with another kanji: 書く -> 描く would spoil 手紙を書く. So 絵を書く is taken first.
    more=re.match("[一-龯々]"+_MORE,s[p:])          # 咲きづら|かった, but not 舞|みたい and 舞|にやすい|店
    if more and old[1:]==new[1:] and len(old)<len(more[0]) and more[0][1:]==t[u+1:u+len(more[0])] and not re.match("みた(?:い[だなでに]|く)|[にてとでがをはも]" if s[p-1:p] in "をに" else "みた|[にてとでがをはも]",s[p+1:]):
        old,new=more[0],t[u:u+len(more[0])]
    verb=not alone or len(old)>1 and old[1:]==new[1:] and all(_VERBAL.fullmatch(w) for w in (old,new)) and (
        not nameable(old) and not nameable(new) or any(_CONJUGATED.match(s,p+i) for i in range(1,len(old))))          # 収め|る and 降ろ|した, but not 望み|が
    if verb and old[1:]==new[1:]:
        tail=re.match("(?:し|か|らか)?[いく]",s[p+1:])          # 優|しい|問題, 暖か|い|お茶
        if tail and len(tail[0])>=len(old) and t[u+1:].startswith(tail[0]):old,new=old[0]+tail[0],new[0]+tail[0]
    q,v=p+len(old),u+len(new)
    rest=one.around(q)
    ending=re.match("っ[たて]|ん[だで]|い[たて]",s[q:]) if len(old)==len(new)>1 and old[:-1]==new[:-1] and _KANJI.fullmatch(old[-1]) and not nameable(new) else None
    if ending and one.border(q) and s[q:q+2]==t[v:v+2] and _helps(s,old+ending[0],new+ending[0]):return old+ending[0],new+ending[0]          # 写真取|って
    if not verb and rest and re.fullmatch("[ぁ-ゖ]+",s[q:rest[1]]) and s[rest[1]:rest[1]+2]==t[v:v+2]!=s[q:q+2] and _helps(s,s[p:rest[1]],new):return s[p:rest[1]],new          # 浮け付|け|時間 -> 受付|時間
    said=reading_of(old),reading_of(new)
    def alike(one,two):return distance(one,two)*2<=max(len(one),len(two))
    near=not all(said) or alike(*said) or fewer_kanji(old,new) or len(old)==len(new)==1 and bool({*ways_of(old)}&{*ways_of(new)})          # 地 and 値
    if verb and re.search(".[いく]$",old) and not fewer_kanji(old,new) and not {sound(flat(way)[0]) for way in ways_of(old)}&{sound(flat(way)[0]) for way in ways_of(new)}:near=False          # 新しい|設定 -> 正しい設定 is no mistake of the recogniser
    if not near and (re.match("[がをにでとはもへの][一-龯々]",old) and old[0]!=new[0] or _KANJI.search(old) and re.match("し[いくかけ]",s[q:])):return None          # 電車|に乗|って -> 電車で座って, 恥ずか|しい -> 難しい
    if not verb and (near or not _KANJI.search(old) or one.border(p) and one.border(q)) and _helps(s,old,new):return old,new          # この|りゅうは: Windows does not see the name
    def helps(n,m):
        """n letters in front and m behind are the same, and with them it is written right."""
        if not n+m or n>min(p,u) or s[p-n:p]!=t[u-n:u] or len(s[q:q+m])<m or s[q:q+m]!=t[v:v+m]:return None
        way=s[p-n:q+m],t[u-n:v+m]
        return way if len(way[0])<=24 and not (n and way[0][0] in "んっゃゅょぁぃぅぇぉー") and _helps(s,*way) else None          # not んも with the next name behind it, where Windows cut まいり|んも
    named=not (verb or same_word(old,new)) and (nameable(new) and (nameable(old) or not fewer_kanji(old,new) or new in _IN_NAMES.get(old,())) or not (_KANJI.search(new) or fewer_kanji(old,new)))
    behind=fewer_kanji(old,new) and one.stem(p) and s[p-1:p] not in "てで"          # 使い|方, 言い|方
    n=m=0
    def whole():
        """To the borders of the words, before and after: 井|上 -> 井ノ上, 二階建|て"""
        nonlocal n,m
        n,m=(max((abs(w[end]-z) for part,z in ends for w in [part.around(z)] if w),default=0) for end,ends in ((0,((one,p),(two,u))),(1,((one,q),(two,v)))))
        if named and s[q:q+m] in _JOINS:m=0          # 望み|に, but 何で for なんで
        if named and s[p-n:p] in _JOINS:n=0          # と|みさき
        # 買った and 売った are one letter apart, and two words. 問い|会わせ and 呼|び出し were misheard.
        if verb and not n and not any(p<z<=q for z in one.starts) and re.fullmatch("[ぁ-ゖ]*",s[q:q+m]):meant=fewer_kanji(old,new) or ways(one,p,q+m)&ways(two,u,v+m)
        else:meant=near or named or n+m and alike(one.said(p-n,q+m),two.said(u-n,v+m))
        return (helps(n,m) or helps(n,0) or helps(0,m)) if meant else None
    def ways(text,a,b):return {sound(flat(way)[0]) for way in (text.said(a,b),*(k+text.text[a+1:b] for k in _ALSO.get(text.text[a],())))}          # 席が|開いた: ひらいた for Windows
    ends=[z for z,_,_ in one.words if z in one.starts and (z<=p or two.words and (z-q+v in two.starts or z==q))]+[len(s)]          # 条件を|見|たした and 満たした
    def stop(z):
        """Where the phrase ends that goes on at z, without a particle"""
        end=next(e for e in ends if e>=z)
        while end>z and (_ENDS_WITH.fullmatch(_beside(one,end,False)) and not (verb and _beside(one,end,False)=="って") or re.search("[一-龯々ァ-ヺーA-Za-z]で$",s[:end])):end-=len(_beside(one,end,False))          # 取|って. 車|で
        return max(z,end)
    def beside():
        """What it is joined to, without a particle in between: マイク|代, 早い|車"""
        i,j=(n,m) if s[q:q+m] not in _JOINS else (0,0)
        left,right=_beside(one,p-i,False),_beside(one,q+j,True)
        if behind and re.fullmatch("[ぁ-ゖ]",left):left=_beside(one,p-i-1,False)+left          # 使|い|方
        if right in ("お","ご"):right+=_beside(one,q+j+1,True)
        elif right:right=s[q+j:stop(q+j+len(right))]          # 書き|出|し, 早く|走|る
        ways=[(i+len(left),max(j,stop(q)-q) if verb else j)] if (re.search("[一-龯々ァ-ヺA-Za-z]",left) or behind and len(left)>1) and not (verb and left in _BEFORE) else []          # 写真|取|って
        if re.match("[おご]?[一-龯々ァ-ヺA-Za-z]",right) or q+j in one.starts and old[-1]=="い" and re.fullmatch("(?!ところ|とこ|ときに|くらい|ぐらい|みたい|ばかり)[ぁ-ゖ]{3,}",right):ways.insert(0 if old[-1]=="い" else 1,(i,j+len(right)))
        return next(filter(None,(helps(*way) for way in ways)),None) if near else None
    def phrase():
        """Words that sound the same are told apart by the word before: 薬が|聞く, 写真を|取った"""
        begin,end=max(z for z in ends if z<=p),stop(q)
        if verb and old[-1]=="い" and s[begin-1:begin]=="は" and re.match("[一-龯々ァ-ヺA-Za-z]",s[end:]):return None          # 今日は|暖かい|日
        if in_kana(old) or any(old in ways and new in ways for ways in _SPELT.values()):return helps(0,end-q)          # あかる|い, 解り|ました
        if not (_KANJI.search(old) and _KANJI.search(new)):return None
        far=max((z for z in ends if z<begin and re.search("[一-龯々ァ-ヺA-Za-z]|^(?![こそあど])[ぁ-ゖ]{3,}[がをに]$|^(?:そう|こう|どう|ああ)$",s[z:begin])),default=p)
        if far==p and not verb:end=stop(min(len(s),next(z for z in ends if z>=q)+1))          # 指揮が|高い for 士気が高い
        while re.fullmatch("[一-龯々ァ-ヺーA-Za-z0-9]+",_beside(one,far,False)) and _beside(one,far,False) not in _BEFORE:far-=len(_beside(one,far,False))          # 送信|先を, but not 昨日|写真を
        if far==p and verb:return None
        return helps(p-far,end-q) if (not verb or len(old)>1) and said[0]==said[1]!="" or ways(one,p,end)&ways(two,u,v+end-q) else None
    # 早い|車, but 足が|早い|人
    order=(whole,beside if behind else phrase)[:1+bool(behind or in_kana(old))] if named else (whole,beside,phrase) if not verb else (beside,phrase,whole) if old[-1]=="い" and not re.search("[がも]$",s[:p]) and not (s[p-1:p]=="の" and re.match("[人方時日事者物所奴]",s[q:])) else (phrase,beside,whole,beside)
    found=next(filter(None,(way() for way in order)),None)
    if named and not found and re.fullmatch("[一-龯々]",old) and re.fullmatch("[ぁ-ゖー]+",new) and re.search("[ぁ-ゖー]$",s[:p]) and not _helps(s,old,new):return None          # まい|林 -> りん would change 林さん, and not this
    return found or ((old,new) if named or verb and alone and _helps(s,old,new) or respelt(old,new) and len(new)>1 else None)

_COUNT=re.compile("[0-9０-９一二三四五六七八九十百千万億]+")
def _bare(before,old,new):
    """The word without a particle that was only added or taken away, みお -> は美緒が, and without the number of a version, ジェミニ2.5 -> Gemini 2.5."""
    m=re.fullmatch("([はがをにへともので]?)([^ぁ-ゖ].*[^ぁ-ゖ]|[^ぁ-ゖ])([はがをにへともので]?)",new)
    if m and (m[1] or m[3]):
        said=reading_of(old)
        ways=lambda kana:(kana,{"は":"わ","へ":"え","を":"お"}.get(kana,kana))
        if said:new=(m[1] if said.startswith(ways(m[1])) else "")+m[2]+(m[3] if said.endswith(ways(m[3])) else "")
    elif re.fullmatch("[ぁ-ゖ]{2,}[はがをにへともので]",old) and old[:-1]==reading_of(new):old=old[:-1]
    number=re.search("[0-9０-９]+$",old)
    if number and new.endswith(number[0]):
        one,two=old[:-len(number[0])],new[:-len(number[0])]
        if one.strip() and two.strip() and one.strip()!=two.strip() and (two!=two.rstrip() or re.search(re.escape(old)+"[.．][0-9０-９]",before)):old,new=one.strip(),two.strip()
    return old,new

def reading_of(word):
    """How a word is said, in hiragana. Empty: only the user knows, Luiz for example."""
    if word in _NAMED_SO:return _NAMED_SO[word]
    words=reader.words(word) or ((word,hiragana(word),True),)
    # Windows takes 陽|菜 for two words, and says ようさい. But 新|しい, 営業|部 and 千葉|市 are said as it tells.
    ways=() if re.search("[ぁ-ゖァ-ヺ]",word) or not _KANJI.search(word) else name_readings(word)          # none for 直線: no name has 線 in it
    if ways and (nameable(word) or len(words)==len(word)<4 and word not in _NO_NAME and not _COUNTED.match(word)):
        if len(words)==len(word)>1:return ways[0]
        words=[(part,_IN_NAMES[part][0] if len(words)>1 and part in _IN_NAMES and not (part in "市部中人町村区日月年本" and len(words[0][0])>1) else kana,_) for part,kana,_ in words]
    if len(words)==2 and re.fullmatch("[みりきるか]",words[1][0]) and words[0][1].endswith(words[1][0]) and nameable(word):words=words[:1]          # 希|み is のぞみ, not のぞみみ
    said=re.sub(r"[\s、。・,.]+","","".join(kana for _,kana,_ in words))
    return said if re.search("[ぁ-ゖ]",said) and not _KANJI.search(said) else ways[0] if ways else ""          # 菜々子

def in_kana(text):
    return bool(re.fullmatch("[ぁ-ゖァ-ヺー・、 ]+",text))

@functools.lru_cache(1000)
def respelt(heard,written):
    """下さい for ください: one word, spelt in two ways"""
    if spelt(heard,written) or (heard,written) in _SAID_TOO:return True
    if not fewer_kanji(heard,written):return False
    # Alone 事 is じ for Windows, and こと in a sentence.
    def inside(a,b):
        t=Text(a+heard+b)
        return t.said(len(a),len(a+heard)) if t.border(len(a)) and t.border(len(a+heard)) else ""
    meant=sound(flat(reading_of(written) or written)[0])
    return same_sound(sound(flat(reading_of(heard))[0]),meant) or meant in (inside(a,b) for a,b in (("その","は"),("見た","が"),("する","に")))

def likely_reading(heard,written):
    """What the user has probably said, when this was heard and that was meant. Two ways when one alone could be wrong"""
    from difflib import SequenceMatcher
    said,meant=reading_of(heard),reading_of(written)
    if in_kana(written) and not in_kana(heard):return meant
    if spelt(heard,written):return heard          # いい for 良い, that is よい for Windows
    if not re.fullmatch("[ぁ-ゖー]+",meant):         # Lab and 43 do not tell how they are said. But 類|椅子 for Luiz was るいす, not たぐいいす
        latin=lambda kana:"".join(unicodedata.name(c).split()[-1].lower() for c in kana if c!="ー")
        ways=[""]
        for part,kana,_ in reader.words(heard) or ():ways=[way+x for way in ways for x in dict.fromkeys((kana,*_IN_NAMES.get(part,())))][:60]
        ways=[way for way in ways if re.fullmatch("[ぁ-ゖー]+",way)]
        return max(ways,key=lambda way:SequenceMatcher(None,latin(way),written.lower()).ratio()) if said and len(ways)>1 else said
    if not said or said==meant:return meant
    tail=re.search("[ぁ-ゖ]{2,}$",written)
    if tail and meant.endswith(tail[0]) and not said.endswith(tail[0]) and undotted(said)!=undotted(meant) and not in_kana(heard):return meant          # 家中 is not かちゅう for 家じゅう
    if re.search("[一-龯々][ぁ-ゖ]",heard) and re.search("[一-龯々][ぁ-ゖ]",written):
        both=[way for way in ways_of(heard) if way in ways_of(written)]
        if both:return both[0]
    # 航|兵 is no name and no word: Windows says わたるへい, letter by letter.
    if re.fullmatch("[一-龯々]{2,}",heard) and len(reader.words(heard) or ())==len(heard) and not name_readings(heard):return meant
    # A name in kanji can be said in many ways. One is what was heard: みお for 美緒 and 澪, りつき for 律稀 and 立木
    if _KANJI.search(written) and len(heard)<6 and len(written)<6:
        ways=name_readings(written)
        if said in ways and len(said)>1 and not (len(meant)>3 and distance(said,meant)==1):return said
        if not in_kana(heard):
            heard_so=name_readings(heard)
            if meant in heard_so or len(meant)>3 and any(distance(meant,x)<2 for x in heard_so[:100]):return meant
            both=next((x for x in ways if len(x)>1 and x in heard_so),"")
            if both:return both
            if len(heard)==1 and nameable(written):return meant          # 練 for 蓮 was れん, not ねり
    if SequenceMatcher(None,said,meant).ratio()>=0.5:
        ways=(said,meant) if in_kana(heard) else (meant,said)
        return "、".join(w for w in ways if w!=said or not everyday([said]))
    # Far apart, one of them is a guess: みお for 美緒, a word, and what Windows tells for the single kanji 美|緒.
    one=lambda text:len(reader.words(text) or ())==1
    return meant if (one(written) or nameable(written)) and not one(heard) and not in_kana(heard) else said

def spelling(heard,lines,written=""):
    """What was written instead of the word, if that can be learnt beside the reading: [heard] or []"""
    # One kanji for a name, 隣 for 鈴, is changed where somebody is meant.
    kanji,latin=_KANJI.search(heard) and (len(heard)>=2 or nameable(written)),re.fullmatch("[A-Za-z](?:[A-Za-z0-9 ]|[-.](?=[A-Za-z])){2,}",heard)
    if re.search(r"[\t|、。]",heard) or spelt(heard,written):return []
    if not respelt(heard,written) and (not kanji and not latin or re.fullmatch("[一二三四五六七八九十百千万億]+",heard) or len(heard)>1 and (heard in COMMON or heard in _KNOWN)):return []
    return [] if any(fold(e.written)==fold(heard) for e in entries(lines)[0]) else [heard]       # another word of the user

_DAILY={flat(word)[0] for word in """アイコン イヤホン エラー ガム ガラス カレー キーボード キロ グラム ケーキ コート コマンド スカート ストーブ スピーカー スプーン ズボン ソファ タブ チラシ テープ トイレ トマト トラ ネクタイ
バグ バス バター バナナ パン ピアノ ピザ ビール ビル フォーク フォルダ ブラウザ プリンター ベルト ペン ボルト マウス マスク メートル メモ メロン モニター ラーメン ライス ラジオ レシート レンズ ログ""".split()}
def ordinary(heard,learnt,written=""):
    """公園 for 講演, ルース for Luiz, 吉田 for 芳田: from now on this word would be written so as well. learnt: see spelling"""
    if same_word(heard,written):return heard in _ONE and heard in _IN_NAMES and bool(re.fullmatch("[ァ-ヺー]+",written))          # 雪 for ユキ. But 時 is とき
    return flat(heard)[0] in _THINGS|_DAILY or (bool(learnt) and len(heard)>1          # one kanji is changed only where somebody is meant
        and (plain(heard) or bool(re.fullmatch("[一-龯々](?:[ぁ-ゖ]{0,2}[うくぐすつぬぶむるい]|[っいんしきえけせてねべめれ]?[ただてで])",heard) or heard[0]!=written[:1] and not fewer_kanji(heard,written) and re.fullmatch("[一-龯々](?:[ぁ-ゖ]{0,2}(?:ば|ま(?:す|した|せん|しょう))|"+_MORE+")",heard)) and not nameable(heard)))          # 書く for 描く

def word_at(text,at,rules=None):
    """(start, end) of the word at this place, None if there is none. Tk would take the whole sentence."""
    if not text[at:at+1].strip() or not re.match(r"\w",text[at]):return None
    a=max(0,at-60)
    for run in re.finditer("[A-Za-z]+(?:[-.][A-Za-z]+)+",text[a:at+60]):          # co-pilot, node.js
        if run.start()<=at-a<run.end():return a+run.start(),a+run.end()
    a,b=at,at+1
    while a and at-a<60 and re.match(r"[\w・]",text[a-1]):a-=1
    while b<len(text) and b-at<60 and re.match(r"[\w・]",text[b]):b+=1
    t=Text(text[a:b]);at-=a
    words=[]
    for x,y,_ in t.words:       # りん|さん, かりん|と
        end=re.search("(?<=[ぁ-ゖー]{2})(?:さん|ちゃん|くん|さま)$|(?<=^りん)と$|(?<=^めい)と$|(?<=^かりん)と$|(?<=^ゆめ)の$",t.text[x:y])
        cut=x+end.start() if end and t.text[x:y] not in COMMON and not _KIN.search(t.text[x:y]) else y
        words+=[(p,q) for p,q in ((x,cut),(cut,y)) if p<q]
    def part(i):
        """What this piece can be a part of. 舞|鈴, まい|りん and 舞|りん are one name, although Windows does not know it."""
        x,y=words[i];word=t.text[x:y]
        if re.fullmatch("[一-龯々]",word):return "kanji","name" if word in _NAMING and word not in _AHEAD else ""
        if re.fullmatch("[A-Za-z0-9]+",word):return "sign",""
        if re.fullmatch("[ァ-ヺー]+",word) and flat(word)[0] not in _CALLS:return "katakana",""          # アンチ|グラビティ
        if not re.fullmatch("[ぁ-ゖー]+",word):return "",""
        # いち|か|と and ここ|な|に: behind these particles comes no other one
        if word in tuple("かねなよわ") and re.match("[がはをもにのとへ]|さん|ちゃん|くん",t.text[y:]) and i and re.fullmatch("[ぁ-ゖー]+",t.text[slice(*words[i-1])]) and t.text[words[i-1][0]:x] not in _PARTICLES:return "","name"
        if word in ("いち","こと","ここ") and t.text[y:y+1] in tuple("かねな") and re.match("[がはをもにのとへ]|さん|ちゃん|くん",t.text[y+1:]):return "","name"
        return "","" if word in COMMON or word in _KNOWN or word in _PARTICLES or _START.match(t.text,x) else "name"
    spans=[]
    for i,(x,y) in enumerate(words):
        kinds={k for k in part(i) if k}
        if spans and kinds&spans[-1][2]:spans[-1]=[spans[-1][0],y,kinds]
        else:spans.append([x,y,kinds])
    found=next(((x,y) for x,y,_ in spans if x<=at<y),None)
    if found and rules is not None:         # a registered way to say something is one word
        found=max([found,*((x,y) for x,y,_ in rules.places(t)[0] if x<=found[0] and found[1]<=y)],key=lambda span:span[1]-span[0])
    return found and (a+found[0],a+found[1])

def problem(readings,written,alone,known=()):
    """What is wrong with the two fields, for the user, and which field it is. known: readings that are in use"""
    if not readings:return "話すことばを、ひらがなで入れてください。",0
    if not written:return "書いてほしい字を入れてください。",1
    # A tab or the end of a line would break the file, and half of an emoji cannot be saved.
    broken=lambda text:any(unicodedata.category(c) in ("Cc","Zl","Zp","Cs") for c in text)
    if broken(written):return "使えない文字（タブや改行など）が入っています。入れ直してください。",1
    # Luiz for Luiz would change nothing. But みお for みお is told from 澪 and 美緒 then.
    if not in_kana(written) and all(r==written or fold(r)==fold(written) and not re.search("[ぁ-ゖァ-ヺ]",written) for r in readings):
        return f"「{shorter(written)}」と話す時の読みを、ひらがなで入れてください。",0
    for reading in readings:
        if reading in known:continue
        if broken(reading):return "使えない文字（タブや改行など）が入っています。入れ直してください。",0
        if not re.search(r"\w",reading):return "話すことばを、ひらがなで入れてください。",0
        if len(fold(reading))<2 and not alone and not respelt(reading,written):
            return f"「{reading}」は短すぎて、ほかの言葉まで変わります。話すとおりのひらがなを、2文字以上で入れてください。",0
        if len(reading)>40:return "話すことばは、40文字までにしてください。",0
    return None

def taken(lines,readings,written,alone,old=None):
    """The readings that another word has now and would lose: [(reading, that word)]"""
    return list(dict.fromkeys((r,e.written) for r in readings for e in others(lines,r,written,alone) if e.written!=old))

def taken_text(lost):
    now={}
    for reading,word in lost[:3]:now.setdefault(reading,[]).append(f"「{shorter(word,10)}」")
    return "今は"+"、".join(f"「{shorter(r,10)}」を"+"".join(words) for r,words in now.items())+("など" if len(lost)>3 else "")+"と書きます。"

def said_alone(rules,readings,written):
    """A long text has the same reading as this word: that one is still written when nothing else is said."""
    for reading in readings:
        phrase=rules.whole(Text(reading),())
        if phrase and phrase!=written:return f"「{shorter(reading,12)}」だけを話した時は、「{shorter(phrase,12)}」のままです。"
    return ""

def everyday(readings):
    """きょう for 京: the word is written only where it is clear that a name is meant."""
    said=[hiragana(fold(r)) for r in readings if not _KANJI.search(r)]
    return bool(said) and all(r in COMMON or r in _KNOWN for r in said)

EVERYDAY="ふだんの言葉と同じ読みなので、名前と分かる時だけ変えます。"
def rarely(readings,written):
    """What the user has to know about a word that is said like an everyday one. Empty: nothing"""
    if not everyday(readings) or any(spelt(r,written) or r!=written and not nameable(r) and respelt(r,written) for r in readings):return ""
    return EVERYDAY if nameable(written) or not _KANJI.search(written) else "ふだんよく使う言葉と同じ読みなので、変わらないことが多いです。"

def shorter(text,most=20):
    return text if len(text)<=most else text[:most]+"…"

def named(words,most=4):
    """美緒、Luiz、舞鈴, and 美緒、Luiz、舞鈴など12件"""
    many=len(words)>most
    return "、".join(shorter(w,8) for w in words[:most-1 if many else most])+(f"など{len(words)}件" if many else "")

# ---- the dictionary: its window ----

GOOD,BAD,PLAIN="ink","bad","sub"         # the letters of an answer, see COLOURS

def give(widget):
    """The keyboard goes there, but never out of another window of this program: the user may be typing in it."""
    at=str(widget.tk.call("focus"))
    if not at or str(widget.tk.call("winfo","toplevel",at))==str(widget.winfo_toplevel()):widget.focus_set()

def second_click():
    """How long Windows waits for the second press of a double click"""
    try:return max(0.2,min(2.0,C.WinDLL("user32").GetDoubleClickTime()/1000))
    except (AttributeError,OSError):return 0.5

class Note:
    """The line for every answer of the window. It keeps its height: nothing jumps."""
    def __init__(self,parent,ttk,look,home):
        """home: a function that gives the field where the keyboard goes when a button goes away under it"""
        self.ttk,self.look,self.home=ttk,look,home
        self.frame=ttk.Frame(parent)
        self.frame.columnconfigure(0,weight=1)
        self.frame.rowconfigure(0,minsize=look.px(44))
        self.text,self.size,self.colour="",13,PLAIN
        self.label=ttk.Label(self.frame,name="answer",style="Sub.TLabel",anchor="w")
        self.label.grid(row=0,column=0,sticky="ew")
        look.follow(self.label,lambda c:self.label.configure(foreground=c[self.colour]))
        self.buttons=ttk.Frame(self.frame)
        self.buttons.grid(row=0,column=1,sticky="e")
        self.frame.bind("<Configure>",lambda _:self.fit(),add="+")

    def fit(self):
        self.label.configure(text=self.look.fold(self.text,self.size,max(200,self.frame.winfo_width()-self.buttons.winfo_reqwidth()-34)))

    def say(self,text,colour=PLAIN,*buttons,size=13,main=False):
        """buttons: (title, what it does). main: the first one is what goes on in this window now"""
        before=self.buttons.winfo_children()
        if self.frame.focus_lastfor() in before:give(self.home())
        for old in before:old.destroy()
        self.text,self.size,self.colour=text.replace(" ","\u00a0"),size,colour
        self.label.configure(foreground=self.look.c[colour],font=self.look.font(size))
        made=[]
        for title,action in buttons:
            # The first one is what the text asks for. It stands at the right, like the one that goes on in every window.
            style="TButton" if made or len(buttons)==1 else "Main.TButton" if main else "Soft.TButton"
            button=self.ttk.Button(self.buttons,text=title,command=action,style=style)
            button.pack(side="right",padx=(0,0 if made else self.look.ends(style)))
            made.append(button)
        if not buttons:self.buttons.configure(width=1)
        self.frame.update_idletasks()
        self.fit()
        return made

class Form:
    """［　］と話したら［　］と書く　［登録］. The same sentence in the window and under the body."""
    def __init__(self,parent,tk,ttk,look,done,main=False):
        """main: the button is the one that goes on in this window, as soon as both fields are filled"""
        self.frame=ttk.Frame(parent)
        self.said,self.written=tk.StringVar(parent),tk.StringVar(parent)
        self.a=ttk.Entry(self.frame,name="said",textvariable=self.said,width=8,font=look.font(15))
        self.b=ttk.Entry(self.frame,name="written",textvariable=self.written,width=8,font=look.font(15))
        self.go=ttk.Button(self.frame,text="登録",style="Soft.TButton",command=done)
        for column,item in enumerate((self.a,ttk.Label(self.frame,text="と話したら",style="Say.TLabel"),self.b,
                                      ttk.Label(self.frame,text="と書く",style="Say.TLabel"),self.go)):
            # The letters of a label would stand a pixel lower than those in the fields.
            item.grid(row=0,column=column,sticky="ew",padx=(0 if column==0 else look.px(12),0),pady=(0,look.px(2) if column in (1,3) else 0))
        self.frame.columnconfigure(0,weight=2,uniform="field")
        self.frame.columnconfigure(2,weight=3,uniform="field")
        self.main,self.asking=main,False
        for value in (self.said,self.written):value.trace_add("write",lambda *_:self.light())
        self.done=done
        self.whole=()           # readings of the file that are not taken apart, whatever is in them
        for field,other in ((self.a,self.b),(self.b,self.a)):
            field.bind("<Return>",lambda _,other=other:self.enter(other))

    def light(self):
        """White is for the one button that goes on. While the window asks something, that is the answer."""
        style="Main.TButton" if self.main and not self.asking and self.said.get().strip() and self.written.get().strip() else "Soft.TButton"
        if str(self.go.cget("style"))!=style:self.go.configure(style=style)

    def quiet(self,asking):
        self.asking=asking
        self.light()

    def enter(self,other):
        # Enter goes to the field that is still empty, and registers when both are filled.
        if other.get().strip():self.done()
        else:other.focus_set()
        return "break"

    def readings(self):
        text,held=self.said.get(),[r for r in self.whole if re.search("[、,，|｜/／]",r)]
        for i,reading in enumerate(held):
            text=re.sub(r"(^|[、,，|｜/／])\s*"+re.escape(reading)+r"\s*(?=$|[、,，|｜/／])",lambda m:m[1]+chr(0xE000+i),text)
        out=[]
        # TCP/IP is one reading, まい/りん are two.
        for reading in re.split("[、,，|｜]|(?<![A-Za-z0-9])[/／]|[/／](?![A-Za-z0-9])",text):
            reading=reading.strip()
            if len(reading)==1 and 0<=ord(reading)-0xE000<len(held):reading=held[ord(reading)-0xE000]
            if reading and fold(reading) not in map(fold,out):out.append(reading)
        return out

    def fill(self,said="",written="",whole=()):
        self.whole=whole
        self.said.set(said)
        self.written.set(written)

class DictionaryWindow:
    GONE="聞いていたことばは、もう一覧にありません。"
    HELP="話すことばは、ひらがなで入れてください。"
    ELSEWHERE="このことばは、ほかの所で消されたか、変わりました。"

    def __init__(self,top,glossary,tk,ttk,look,room,saved=lambda:None,answered=lambda done=None:None,closed=lambda:None):
        """room: the free part of the screen. saved: is called after every change of the file.
        answered: is called when the user has decided about the names among the short phrases, see choose.
        done: (the change, what to say about it) when this window goes away with the answer.
        closed: is called when the window goes away after it has asked"""
        self.top,self.file,self.tk,self.ttk,self.look,self.saved,self.answered,self.closed=top,glossary,tk,ttk,look,saved,answered,closed
        self.editing=None               # (written, alone) of the row that is being changed
        self.base=("","",False)         # what stands in the fields without any doing of the user
        self.reminder=None              # what the note said when it told of the names, see remind
        self.asking=False               # the window shows the question and nothing else, see parts
        self.chosen=None                # while the question about the short phrases is open: what is marked
        self.asked=set()                # the names that it is about
        self.changes=[]                 # what this window has changed: (change of the file, what to say when it is taken back)
        self.text=None                  # the window with the file as text, see expert
        self.unread=""                  # why the file cannot be read
        self.at_row=0.0,0,0             # when and where a row of the list was pressed
        self.tight=None                 # (row, room that the two words take from it), see follow_row
        self.ticks=[]
        self.stamp,self.rows,self.bad,self.rules,self.at=None,[],[],glossary.current,{}
        top.title("辞書")
        px=look.px
        self.room=left,upper,right,lower=room
        width,height=min(px(680),right-left-40),min(px(640),lower-upper-60)
        top.geometry(f"{width}x{height}+{(left+right-width)//2}+{upper+(lower-upper-height-30)//2}")
        top.minsize(min(px(600),width),min(px(520),height))
        # One edge at the left and one at the right. A button without a ground stands out by the room around its word.
        edge=dict(padx=(px(look.EDGE),px(look.EDGE)))

        self.box=ttk.Frame(top)
        self.box.pack(fill="x",pady=(px(16),0),padx=(px(look.EDGE),px(look.EDGE-look.RING)))
        self.form=Form(self.box,tk,ttk,look,self.register,True)
        self.form.frame.pack(fill="x")
        self.alone=tk.BooleanVar(top)
        self.under=under=ttk.Frame(top)
        under.pack(fill="x",pady=(px(6),0),padx=(px(look.EDGE-2),px(look.EDGE-look.WORD)))
        ttk.Checkbutton(under,text="文の中では使わない",variable=self.alone).pack(side="left")
        self.leave=ttk.Button(under,text="やめる",command=self.stop_editing)
        ttk.Frame(under,height=self.leave.winfo_reqheight(),width=1).pack(side="right")     # nothing moves when it appears

        self.note=Note(top,ttk,look,lambda:self.form.a)
        self.note.frame.pack(fill="x",pady=(px(2),0),padx=(px(look.EDGE),px(look.EDGE-look.WORD)))

        # From the bottom, so that a low window takes from the list and never from a button.
        low=ttk.Frame(top)
        low.pack(side="bottom",fill="x",pady=(px(8),px(20)),padx=px(look.EDGE-look.WORD))
        self.close_button=ttk.Button(low,text="閉じる",command=self.finish)
        self.close_button.pack(side="right")
        self.keep_button=ttk.Button(low,text="今のまま",command=self.keep_short)
        self.lines_button=ttk.Button(low,text="ファイルを直接編集…",command=self.expert)
        self.lines_button.pack(side="left")
        # The bottom row keeps its height when the button gets a ground.
        ttk.Frame(low,height=ttk.Button(low,text="閉",style="Main.TButton").winfo_reqheight(),width=1).pack(side="left")

        self.low,self.trying=low,ttk.Frame(top)
        trial=self.trying
        trial.pack(side="bottom",fill="x",pady=(px(12),0),**edge)
        trial.columnconfigure(1,weight=1)
        ttk.Label(trial,text="ためす",style="Say.TLabel").grid(row=0,column=0,sticky="w",pady=(0,px(2)))
        self.trial=tk.StringVar(top)
        self.try_entry=ttk.Entry(trial,name="trial",textvariable=self.trial,font=look.font(15))
        self.try_entry.grid(row=0,column=1,sticky="ew")
        self.rows_shown=2 if height>=px(560) else 1
        self.shown=tk.Text(trial,height=self.rows_shown,wrap="char",takefocus=False,cursor="arrow",**{**look.sheet(13),"padx":0,"pady":px(4)})
        self.shown.tag_configure("new",font=look.font(13,True))
        look.inks(self.shown,"ground","sub",new=("foreground","fresh"))
        self.shown.grid(row=1,column=1,sticky="ew")
        self.trial.trace_add("write",lambda *_:self.attempt())

        lists=ttk.Frame(top)
        lists.pack(fill="both",expand=True,pady=(px(8),0),padx=(px(32-look.WORD),px(4)))
        self.bar=bar=ttk.Frame(lists)
        bar.pack(fill="x",pady=(0,px(8)),padx=(px(look.WORD),px(look.EDGE-4)))
        self.count=ttk.Label(bar,style="Say.TLabel")
        self.count.pack(side="left")
        self.search=tk.StringVar(top)
        self.finder=ttk.Frame(bar)
        self.finder.pack(side="right")
        self.search_entry=ttk.Entry(self.finder,name="search",textvariable=self.search,width=16,font=look.font(13))
        self.search_entry.pack(side="right")
        ttk.Label(self.finder,text="さがす",style="Dim.TLabel").pack(side="right",padx=px(12))
        self.search.trace_add("write",lambda *_:self.fill())
        self.broken=ttk.Frame(lists)
        self.broken_text=ttk.Label(self.broken)
        look.follow(self.broken_text,lambda c:self.broken_text.configure(foreground=c[BAD]))
        self.broken_text.pack(side="left",padx=px(look.WORD))
        ttk.Button(self.broken,text="その行を見る",command=self.expert).pack(side="right",padx=(0,px(look.EDGE-look.WORD-4)))
        self.area=area=ttk.Frame(lists,height=px(34*4))
        area.pack(fill="both",expand=True)
        self.tree=ttk.Treeview(area,columns=("said","written","tick"),show="",style="Words.Treeview",selectmode="extended",height=4)
        self.tree.tag_configure("part",font=look.font(13))
        look.follow(self.tree,lambda c:self.tree.tag_configure("part",foreground=c["dim"]))
        scroll=ttk.Scrollbar(area,orient="vertical",command=self.tree.yview)
        def moved(first,last):
            scroll.set(first,last)
            if float(first)<=0 and float(last)>=1:scroll.place_forget()
            else:scroll.place(relx=1,y=0,height=self.tree.winfo_height(),anchor="ne")
            self.follow_row()
        self.tree.configure(yscrollcommand=moved)
        # What can be done with a word stands on its row, and only there.
        self.change_button=ttk.Button(area,text="編集",command=self.edit,style="Row.TButton",takefocus=False)
        self.delete_button=ttk.Button(area,text="消す",command=self.delete,style="Row.TButton",takefocus=False)
        self.nothing=ttk.Label(area,style="Dim.TLabel",justify="center")
        seen=[None]
        def columns(_=None):
            """The two columns stand under the two fields, and what is tried under the second one."""
            # No row is cut in two, and the bar has its place beside the rows.
            row=px(34)
            wide,high,at=area.winfo_width()-px(28-look.WORD),max(1,area.winfo_height()//row)*row,self.form.b.winfo_x()
            if at<px(60) or wide<px(120) or (wide,high,at)==seen[0]:return
            seen[0]=wide,high,at
            self.tree.place(x=0,y=0,width=wide,height=high)
            self.tree.column("said",width=at,minwidth=60,stretch=False)
            self.tree.column("written",width=wide-at-px(36),minwidth=60,stretch=False)
            self.tree.column("tick",width=px(36),minwidth=20,stretch=False,anchor="e")
            trial.columnconfigure(0,minsize=at)
            for i,entry in self.at.items():self.tree.item(i,values=self.cells(entry,self.tight[1] if self.tight and self.tight[0]==i else 0))
            top.after_idle(self.room_for_trial)
            top.after_idle(self.follow_row)
        for moving in (self.form.frame,self.form.b):moving.bind("<Configure>",columns,add="+")
        area.bind("<Configure>",columns,add="+")
        self.tree.bind("<<TreeviewSelect>>",lambda _:self.selected())
        self.tree.bind("<Button-1>",self.pressed)
        for button in (self.change_button,self.delete_button):
            button.bind("<ButtonPress-1>",self.second_press)
            button.bind("<MouseWheel>",lambda event:self.tree.event_generate("<MouseWheel>",delta=event.delta))
        self.tree.bind("<space>",lambda _:self.toggle(self.tree.focus()))
        self.tree.bind("<Double-Button-1>",lambda event:self.toggle(self.tree.identify_row(event.y)) or
                       (self.edit() if self.tree.identify_row(event.y) else None))
        for key in ("<Return>","<F2>"):self.tree.bind(key,lambda _:(self.edit(),"break")[1])
        self.tree.bind("<Delete>",lambda _:(self.delete(),"break")[1])
        for key in ("<Up>","<Down>"):self.tree.bind(key,lambda _:self.first_row())
        self.search_entry.bind("<Escape>",lambda _:(self.search.set(""),"break")[1] if self.search.get() else None)
        top.bind("<Escape>",lambda _:self.escape())
        # In a field the user means the letters, not the word that was registered before.
        top.bind("<Control-z>",lambda event:None if event.widget.winfo_class()=="TEntry" else (self.undo(),"break")[1])
        top.bind("<Control-f>",lambda _:(self.search_entry.focus_set(),"break")[1])
        # On this window only: in the program itself Enter must not press the OK button.
        top.bind("<Return>",lambda event:event.widget.invoke() if event.widget.winfo_class()=="TButton" else None)
        top.protocol("WM_DELETE_WINDOW",self.close)
        self.say(self.HELP)
        for value in (self.form.said,self.form.written,self.alone):value.trace_add("write",lambda *_:self.edited())
        self.load()
        self.form.a.focus_set()
        look.title(top)
        top.after(1000,self.watch)

    # what is shown

    def say(self,text,colour=PLAIN,*buttons):
        """Something else than the question about the short phrases stands in the note now."""
        if self.chosen is not None:
            self.chosen=None
            self.show_rows([])
        # Two buttons are a question. The one with the line of gold answers it.
        self.form.quiet(len(buttons)>1)
        return self.note.say(text,colour,*buttons,main=len(buttons)>1)

    def rest(self):
        """What stands in the note when there is nothing to say. Advice that has been followed is gone."""
        self.say("" if self.form.said.get().strip() else self.HELP)

    def edited(self):
        """A letter was typed: a question about the text before is over."""
        if self.chosen is None and (self.form.asking or self.note.text==("" if self.form.said.get().strip()=="" else self.HELP)):self.rest()

    def load(self):
        before,self.unread=self.unread,""
        try:
            self.stamp=self.file.raw()
            lines=split_lines(self.stamp)
        except (OSError,UnicodeError) as exc:
            lines=[]
            if isinstance(exc,OSError):self.stamp=False         # read again as soon as that is possible
            self.unread=self.file.UNREADABLE if isinstance(exc,OSError) else self.file.ENCODED
            self.say(self.unread,BAD)
        self.form.go.state(["disabled" if self.unread else "!disabled"])
        if before and not self.unread:self.say("辞書のファイルを読み直しました。")
        self.rows,self.bad=entries(lines)
        if not self.unread:
            # The row that is being changed, or the names that the question is about, can go away elsewhere.
            if self.editing and self.editing not in [(e.written,e.alone) for e in self.rows]:
                if self.typed():
                    self.new_word()
                    self.say(self.ELSEWHERE+"入れた文字は残してあります。登録を押すと、新しく登録します。",BAD)
                else:
                    self.stop_editing(quiet=True)
                    if self.chosen is None:self.say(self.ELSEWHERE,BAD)
            if self.reminds():self.remind()
            if self.chosen is not None:
                asked,words=self.asked,{e.written for e in self.rows if not e.alone}
                self.chosen&={e.written for e in self.rows if e.alone}
                if not short_names(self.rows):self.say("文の中でも使うようになっています。" if asked<=words else self.GONE)
        self.rules=self.file.rules()
        if self.file.trouble.startswith(self.file.TOO_LARGE):self.say(self.file.trouble,BAD)
        self.fill()
        self.attempt()

    def watch(self):
        """The body registers words too, while this window is open."""
        if not self.top.winfo_exists():return
        try:
            if self.file.raw()!=self.stamp:self.load()
        except OSError:pass
        self.top.after(1000,self.watch)

    def fill(self):
        picked=[(e.written,e.alone) for e in self.picked()]
        at=next((i for i,row in enumerate(self.at) if row==self.tree.focus()),0)        # self.at has the rows without the heading
        self.tree.delete(*self.tree.get_children())
        wanted=fold(self.search.get())
        shown,part=0,False
        self.at,self.tight={},None
        for i,entry in enumerate(self.rows):
            if wanted and not any(wanted in fold(x) for x in (entry.written,*entry.readings)):continue
            if self.chosen is not None and not entry.alone:continue
            if self.chosen is None and entry.alone and not part:
                part=True
                self.tree.insert("","end",iid="part",values=("文の中では使わない",""),tags=("part",))
            self.tree.insert("","end",iid=str(i),values=self.cells(entry))
            self.at[str(i)]=entry
            shown+=1
        total=len(self.rows)
        rows=[row for row in self.tree.get_children() if row!="part"]
        if rows:        # The arrow keys need a place to begin.
            at=min(at,len(rows)-1)
            self.tree.focus(rows[at])
            self.tree.see(rows[at]) if at else self.tree.yview_moveto(0)         # with the heading above the first row
        self.count.configure(text="今は、文の中では使っていません。" if self.chosen is not None else "登録したことば" if self.unread else f"登録したことば　{shown}件（全部で{total}件）" if wanted else f"登録したことば　{total}件")
        text="" if shown else "一覧を出せません。登録したことばは、ファイルに残っています。" if self.unread else "見つかりません。" if self.rows else "まだ登録がありません。\n例　「うちぎき」と話したら「打聞」と書く"
        if text:
            self.nothing.configure(text=text)
            self.nothing.place(relx=0.5,rely=0.55,anchor="center")
        else:self.nothing.place_forget()
        if self.bad:
            numbers="、".join(map(str,self.bad[:3]))+("など" if len(self.bad)>3 else "")
            self.broken_text.configure(text=f"ファイルの{numbers}行目が読めません。ほかの登録は使えます。")
            self.broken.pack(fill="x",pady=(0,4),after=self.bar)
        else:self.broken.pack_forget()
        self.show_rows(picked)

    def cells(self,entry,less=0):
        """The two texts of a row. One that has no room ends with …, and not in the middle of a word that then looks like another one.
        less: what the two words at the end of the row take"""
        px,wide=self.look.px,lambda column:int(self.tree.column(column,"width"))
        room=wide("written")-2*px(self.look.WORD)
        if less:room=min(room,wide("written")+wide("tick")-less-px(self.look.WORD)-px(8))
        return self.look.cut("、".join(entry.readings),15,wide("said")-2*px(self.look.WORD)),self.look.cut(entry.written,15,max(px(40),room))

    def picked(self):
        return [self.at[i] for i in self.tree.selection() if i in self.at] if self.tree.get_children() else []

    def selected(self):
        # The arrow keys move through the list, they do not answer the question.
        if self.chosen is not None and {e.written for e in self.picked()}!=self.chosen&{e.written for e in self.at.values()}:
            self.show_rows([])
        self.buttons()

    def pressed(self,event):
        self.at_row=time.monotonic(),event.x_root,event.y_root
        return self.toggle(self.tree.identify_row(event.y))

    def second_press(self,event):
        """The first press of a double click marks the row and puts the words there. The second one means the row, not the word that has come under it.
        Who has moved the mouse means the word."""
        when,x,y=self.at_row
        if time.monotonic()-when>=second_click()+0.1 or max(abs(event.x_root-x),abs(event.y_root-y))>self.look.px(8):return None
        self.edit()
        return "break"

    def first_row(self):
        """The first press of an arrow key marks the row where the list begins."""
        if self.chosen is not None or self.tree.selection() or not self.tree.focus():return None
        self.tree.selection_set(self.tree.focus())
        return "break"

    def parts(self):
        """While the question is open, the window is about nothing else: a list, and two answers."""
        asks=self.chosen is not None
        if asks==self.asking:return
        self.asking=asks
        px,places=self.look.px,getattr(self,"places",{})
        if asks:
            self.places=places={part:part.pack_info() for part in (self.box,self.under,self.trying,self.finder,self.lines_button)}
            for part in places:part.pack_forget()
            self.keep_button.pack(side="right")
            self.note.frame.pack_configure(pady=(px(14),0))
            self.tree.focus_set()           # 選ぶ was pressed, here or in the small window
        else:
            self.keep_button.pack_forget()
            self.under.pack(places[self.under],before=self.note.frame)
            self.box.pack(places[self.box],before=self.under)
            self.trying.pack(places[self.trying],after=self.low)
            for part in (self.finder,self.lines_button):part.pack(places[part])
            self.note.frame.pack_configure(pady=(px(2),0))
            give(self.form.a)
        self.tree.configure(style="Ask.Treeview" if asks else "Words.Treeview")
        self.fill()

    def buttons(self):
        self.parts()
        rows=[] if self.chosen is not None else self.picked()
        self.change_button.state(["!disabled" if len(rows)==1 else "disabled"])
        self.delete_button.state(["!disabled" if rows else "disabled"])
        # Marked and closed: the user thinks that this was the answer. So the button says it, and does it.
        self.close_button.configure(text=f"選んだ{len(self.chosen)}件を使う" if self.chosen else "閉じる",style="Main.TButton" if self.chosen else "TButton")
        self.close_button.pack_configure(padx=(0,self.look.ends("Main.TButton" if self.chosen else "TButton")))
        self.follow_row()

    def follow_row(self):
        """The two words stand at the end of the marked row. With several marked ones they belong to all of them."""
        if not self.tree.winfo_exists():return
        rows=self.tree.selection() if self.chosen is None else ()
        row=self.tree.focus() if self.tree.focus() in rows else rows[-1] if rows else None
        place=self.tree.bbox(row) if row and row in self.at else None
        px,right=self.look.px,0
        for button,wanted in ((self.delete_button,bool(place)),(self.change_button,bool(place) and len(rows)==1)):
            if not wanted:
                button.place_forget()
                continue
            button.place(in_=self.tree,relx=1,x=-px(right),y=place[1]+place[3]//2,anchor="e")
            right+=button.winfo_reqwidth()/self.look.k
        tight=(row,px(right)) if place else None
        if tight!=self.tight:
            before,self.tight=self.tight,tight
            for i in {one[0] for one in (before,tight) if one and one[0] in self.at}:self.tree.item(i,values=self.cells(self.at[i],tight[1] if tight and tight[0]==i else 0))
        # While the window asks, a tick stands at the end of every chosen row that is seen.
        boxes=[box for box in map(self.tree.bbox,self.tree.selection() if self.chosen is not None else ()) if box]
        while len(self.ticks)<len(boxes):
            tick=self.ttk.Label(self.area,image=self.look.tick)
            tick.bind("<ButtonPress-1>",lambda event:self.toggle(self.tree.identify_row(event.y_root-self.tree.winfo_rooty())))
            tick.bind("<MouseWheel>",lambda event:self.tree.event_generate("<MouseWheel>",delta=event.delta))
            self.ticks.append(tick)
        for i,tick in enumerate(self.ticks):
            if i<len(boxes):tick.place(in_=self.tree,relx=1,x=-px(self.look.WORD),y=boxes[i][1]+boxes[i][3]//2,anchor="e")
            else:tick.place_forget()

    def show_rows(self,wanted,look=False):
        """Mark these rows, given as (written, alone), and bring the first one into view.
        While the question about the short phrases is open, its answer is marked and nothing else, and only look moves the list."""
        if self.chosen is not None:wanted=[(written,True) for written in self.chosen]
        found=[i for i,entry in self.at.items() if (entry.written,entry.alone) in wanted]
        self.tree.selection_set(found)
        if found and self.tree.focus() not in found and (self.chosen is None or look):
            self.tree.focus(found[0])
            for row in (found[-1],found[0],self.tree.prev(found[0])):
                if row:self.tree.see(row)
        self.buttons()

    def attempt(self):
        """The same sentence as it would be written. What the dictionary writes is bright."""
        text=self.trial.get()[:300]
        self.shown.configure(state="normal")
        self.shown.delete("1.0","end")
        if not text.strip():
            self.shown.insert("end","例　うちぎきで話す")
        else:
            pieces=self.rules.pieces(text)
            if "".join(piece for piece,_ in pieces)==text:
                self.shown.insert("end","変わりません。話した時は声からも探します。違う字で出る時は、その字も「、」で区切って左の欄に足せます。")
            else:
                for piece,new in pieces:self.shown.insert("end",piece,("new",) if new else ())
        self.shown.configure(state="disabled")
        self.room_for_trial()

    def room_for_trial(self):
        """The answer has two lines. It takes more from the list only when it needs them, and leaves it three rows."""
        if not self.shown.winfo_exists() or self.shown.winfo_width()<self.look.px(100):return
        needed=int(self.shown.tk.call(self.shown,"count","-update","-displaylines","1.0","end"))
        line=int(self.shown.tk.call("font","metrics",str(self.shown.cget("font")),"-linespace"))+int(str(self.shown.cget("spacing2")))
        spare=(self.tree.winfo_height()-self.look.px(34)*3)//line if self.tree.winfo_ismapped() else 0
        rows=max(self.rows_shown,min(4,needed,int(self.shown.cget("height"))+spare))
        if int(self.shown.cget("height"))!=rows:self.shown.configure(height=rows)
        if needed>rows and self.shown.tag_ranges("new"):self.shown.see("new.first")

    # what the user does

    def failed(self,exc):
        editing=self.editing
        self.load()
        if isinstance(exc,Refused):self.say(str(exc)+("入れた文字は残してあります。" if self.form.said.get() or self.form.written.get() else ""),BAD)
        elif self.editing==editing:self.say(self.ELSEWHERE,BAD)       # else load() has said it

    def change(self,edit,back):
        """-> was anything changed. None: it could not be, and the user knows. back: what is said when it is taken back"""
        try:change=self.file.save(edit)
        except (Refused,Changed) as exc:
            self.failed(exc)
            return None
        if change:
            self.changes.append((change,back))
            self.saved()
        return bool(change)

    def register(self,*agreed):
        """agreed: the questions about just this content that the user has answered with yes"""
        readings,written,alone,old=self.form.readings(),self.form.written.get().strip(),self.alone.get(),self.editing
        content=(tuple(readings),written,alone,old)
        def ask(what,text,yes,*others):
            """True: the user is asked, and the button comes back here."""
            key=(what,content)
            if key in agreed:return False
            self.say(text,GOOD,(yes,lambda:self.register(*agreed,key)),*others)[0].focus_set()
            return True
        spelling=[r for r in readings if respelt(r,written) and not nameable(r)]          # 時 for とき: the same word, written with kana
        if readings and written and not old and not spelling and in_kana(written) and not any(in_kana(r.rstrip("。！？!?")) for r in readings if len(r)<=len(written) or not alone):
            text="左右が逆のようです。"+("左に短いことば、右に長い文を入れます。" if alone else "左には話すことばを、ひらがなで入れます。")
            if ask("sides",text,"このまま登録",("入れ替える",self.swap) if len(readings)==1 else ("やめる",lambda:self.say("登録していません。"))):return
        try:lines=self.file.lines()
        except Refused as exc:return self.failed(exc)
        if not alone and in_kana(written) and readings and all(len(r)==1 and respelt(r,written) for r in readings):readings.append(written)          # とき for 時, in a sentence too
        row=same_row(lines,*old) if old else None
        wrong=problem(readings,written,alone,row.readings if row else ())
        if wrong:
            self.say(wrong[0],BAD)
            (self.form.a,self.form.b)[wrong[1]].focus_set()
            return
        lost=taken(lines,readings,written,alone,old and old[0])
        if lost and ask(tuple(lost),taken_text(lost)+f"「{shorter(written)}」に変えますか？","変える",("やめる",lambda:self.say("変えていません。"))):return
        seen=self.form.whole
        done=self.change((lambda lines:change_word(lines,old,readings,written,alone,seen)) if old else (lambda lines:add_word(lines,readings,written,alone)),
                         f"「{shorter(old[0])}」を直す前に戻しました。" if old else f"「{shorter(written)}」の登録を取り消しました。")
        if done is None:return
        self.chosen=None
        self.stop_editing(quiet=True)
        self.search.set("")
        self.load()
        only=alone or all(len(fold(r))<2 for r in readings)          # one letter is written only where it is said alone
        self.show_rows([(written,only)])
        self.form.a.focus_set()
        if not done:
            self.say(f"「{shorter(written)}」は、もう登録してあります。")
            return
        kanji=[r for r in readings if _KANJI.search(r)]
        said=next((r for r in readings if r not in kanji),readings[0])
        self.say(("直しました。" if old else "変えました。" if lost else "登録しました。")+(f"「{shorter(spelling[0])}」は「{shorter(written)}」と書きます。" if spelling and not only and said in (*spelling,written) else
                  f"「{said}」と{'だけ' if only else ''}話すと「{shorter(written)}」と書きます。")+
                 ("" if only else said_alone(self.rules,readings,written) or
                  ("" if spelling else "ひらがなの読みも足すと、もっと確かに直ります。" if len(kanji)==len(readings) else rarely(readings,written))),
                 GOOD,("元に戻す",self.undo))

    # the question about the names among the short phrases

    def choose(self):
        """The names among the short phrases are marked. A click marks one more or one less."""
        if self.unread:return           # nothing is known about them
        names={e.written for e in short_names(self.rows)}
        if not names:return self.answered()
        self.chosen,self.asked=names,set(names)
        self.search.set("")
        self.form.quiet(False)
        self.note.say("文の中でも使うことばを選んでください。",GOOD,size=15)
        self.show_rows([],True)

    def toggle(self,row):
        if self.chosen is None:return None
        entry=self.at.get(row)
        if entry and entry.alone:
            self.chosen^={entry.written}
            self.tree.focus(row)
            self.show_rows([])
        return "break"

    def words_now(self):
        """-> was the question answered"""
        chosen,before=[e.written for e in self.rows if e.alone and e.written in (self.chosen or ())],[e.written for e in self.rows]
        if not chosen:return False
        done=self.change(lambda lines:to_words(lines,chosen),f"「{shorter(chosen[0])}」{f'など{len(chosen)}件' if len(chosen)>1 else ''}を元に戻しました。")
        if done is None:return False
        self.chosen=None
        self.load()
        words,text,bad=became(chosen,before,{(e.written,e.alone) for e in self.rows})
        self.answered((self.changes[-1][0] if done else None,text))
        self.show_rows([(w,False) for w in words])
        self.say(text,BAD if bad else GOOD,*([("元に戻す",self.undo)] if done else []))
        return True

    KEPT="今のままにしました。「辞書」の一覧の「編集」から、いつでも変えられます。"
    def keep_short(self):
        self.answered()
        self.settled()

    def remind(self):
        """The question was closed without an answer. It stands here again, and marks nothing by itself."""
        names=[] if self.unread else short_names(self.rows)
        if names:
            self.say(named([e.written for e in names])+"は、文の中では使っていません。",PLAIN,("選ぶ",self.choose))
            self.reminder=self.note.text
        elif self.reminds():self.rest()

    def reminds(self):
        return self.reminder is not None and self.note.text==self.reminder

    def settled(self,text=None):
        """The question was answered, here or in the small window. text: what has become of the names"""
        if self.chosen is None and not self.reminds():return
        self.say(text or self.KEPT)
        if text:self.load()

    # changing, deleting, taking back

    def swap(self):
        self.form.fill(self.form.written.get(),self.form.said.get())
        self.say("入れ替えました。よければ登録を押してください。")
        self.form.go.focus_set()

    def put(self,said="",written="",alone=False,whole=()):
        """Fill the fields. What stands there now is nothing that the user could lose."""
        self.form.fill(said,written,whole)
        self.alone.set(alone)
        self.base=(said,written,alone)

    def edit(self,agreed=False):
        rows=[] if self.chosen is not None else self.picked()
        if len(rows)!=1:return
        if self.typed() and not agreed:
            self.say(self.typed(),GOOD,("保存" if self.editing else "登録",self.register),("消して、選んだことばを編集",lambda:self.edit(True)))
            return
        entry=rows[0]
        self.editing=(entry.written,entry.alone)
        self.put("、".join(entry.readings),entry.written,entry.alone,tuple(entry.readings))
        self.form.go.configure(text="保存")
        self.leave.pack(side="right")
        self.say(f"「{shorter(entry.written)}」を直しています。話すことばが2つ以上あれば「、」で区切ります。")
        self.form.a.focus_set()
        self.form.a.icursor("end")

    def new_word(self):
        """What stands in the fields is no change of a row any more."""
        self.editing,self.base=None,("","",False)
        self.form.go.configure(text="登録")
        self.leave.pack_forget()

    def escape(self):
        """Esc: first out of the change of a row, then out of the window. What was typed is not thrown away without a word."""
        if not self.editing:self.close()
        elif self.typed():self.say(self.typed(),GOOD,("保存",self.register),("直した内容を消す",self.stop_editing))[0].focus_set()
        else:self.stop_editing()

    def stop_editing(self,quiet=False):
        self.put()
        self.new_word()
        if not quiet:
            self.say("変えていません。")
            self.form.a.focus_set()

    def delete(self):
        rows=[] if self.chosen is not None else [(e.written,e.alone) for e in self.picked()]
        if not rows:return
        def edit(lines):
            for row in rows:lines=remove_word(lines,*row)
            return lines
        which=f"「{shorter(rows[0][0])}」{f'など{len(rows)}件' if len(rows)>1 else ''}"
        if self.change(edit,which+"を戻しました。") is None:return
        if self.editing in rows and not self.typed():self.stop_editing(quiet=True)
        self.load()
        self.say(which+"を消しました。",GOOD,("元に戻す",self.undo))

    def undo(self):
        """The last change of this window. What was registered under the body stays."""
        if not self.changes:
            if self.chosen is None:self.say("この窓で変えたことばは、もうありません。")
            return
        change,text=self.changes.pop()
        try:done=self.file.undo(change)
        except Refused as exc:
            self.changes.append((change,text))
            return self.failed(exc)
        except Changed:
            self.load()
            self.say("その後の変更と重なるため、元に戻せませんでした。一覧で直してください。",BAD)
            return
        if done:self.saved()
        self.load()
        self.say(text)

    def typed(self):
        """What stands in the fields and would be lost. Empty: nothing"""
        now=(self.form.said.get().strip(),self.form.written.get().strip(),self.alone.get())
        if now==self.base or not self.editing and not any(now[:2]):return ""
        return "直した内容を、まだ保存していません。" if self.editing else "まだ登録していない文字があります。"

    def lines_changed(self):
        return bool(self.text and self.text.winfo_exists() and self.text.edit_modified())

    def unsaved(self):
        """The same with the window for the file."""
        return self.typed()+("直接編集の窓に、まだ保存していない変更があります。" if self.lines_changed() else "")

    def finish(self):
        """The button at the bottom. While names are marked it is the answer as well."""
        if self.chosen and not self.words_now():return
        self.close()

    def close(self):
        if self.typed():
            self.say(self.typed(),GOOD,("保存" if self.editing else "登録",self.register),
                     ("保存しないで閉じる" if self.editing else "登録しないで閉じる",self.leave_lines))
        else:self.leave_lines()

    def leave_lines(self):
        if self.lines_changed():self.ask_lines()
        else:
            self.top.destroy()
            if self.asked:self.closed()

    def expert(self):
        """The file as text, for those who know it."""
        tk,ttk=self.tk,self.ttk
        if self.text and self.text.winfo_exists():
            self.text.winfo_toplevel().lift()
            self.text.focus_set()
            return
        try:base=self.file.lines()
        except Refused as exc:return self.failed(exc)
        top=tk.Toplevel(self.top)
        top.title("辞書のファイルを直接編集")
        px=self.look.px
        left,upper,right,lower=self.room
        width,height=self.top.winfo_width(),round(self.top.winfo_height()*0.8)
        top.geometry(f"{width}x{height}+{max(left,min(self.top.winfo_x()+24,right-width-16))}+{max(upper,min(self.top.winfo_y()+24,lower-height-40))}")
        top.transient(self.top)
        ttk.Label(top,text="1行に「種類、書く字、読み」をタブで区切って書きます。読みが2つ以上なら | で区切ります。\n"
                           "種類　name・term 文の中でも使う　　exact・shortcut 文の中では使わない",
                  style="Sub.TLabel").pack(anchor="w",padx=px(32),pady=(px(16),px(8)))
        note=Note(top,ttk,self.look,lambda:self.text)
        low=ttk.Frame(top)
        low.pack(side="bottom",fill="x",padx=px(28),pady=(px(4),px(20)))
        note.frame.pack(side="bottom",fill="x",padx=(px(32),px(20)),pady=(px(8),0))
        area=ttk.Frame(top)
        area.pack(fill="both",expand=True)
        self.text=text=tk.Text(area,name="lines",wrap="none",undo=True,height=6,**self.look.sheet(13))
        width=text.tk.call("font","measure",text.cget("font"),"shortcut   ")
        text.configure(tabs=(width,width*4))
        text.pack(fill="both",expand=True)
        self.look.scrolled(text)
        plain=[line.rstrip("\r\n") for line in base]
        text.insert("1.0","\n".join(plain)+("\n" if base and line_end(base[-1]) else ""))
        text.edit_reset()
        text.edit_modified(False)
        self.look.inks(text,bad=("background","bad_ground"))
        def mark(numbers):
            text.tag_remove("bad","1.0","end")
            for n in numbers:text.tag_add("bad",f"{n}.0",f"{n}.0 lineend +1c")
            if numbers:
                text.see(f"{numbers[0]}.0")
                text.mark_set("insert",f"{numbers[0]}.0")
        def written():
            """The lines of the text. One that was not touched keeps every byte, its end as well."""
            from difflib import SequenceMatcher
            now=text.get("1.0","end-1c").split("\n")
            while now and not now[-1].strip():now.pop()
            end,out=file_end(base),[]
            for tag,a,b,c,d in SequenceMatcher(None,plain,now,autojunk=False).get_opcodes():
                out+=base[a:b] if tag=="equal" else [line+end for line in now[c:d]]
            return [line if line_end(line) or i==len(out)-1 else line+end for i,line in enumerate(out)]
        def save():
            mine=written()
            bad=[n for n in entries(mine)[1] if mine[n-1] not in base]
            if bad:
                mark(bad)
                note.say(f"{bad[0]}行目が読めません。種類、書く字、読みの間をタブで区切ってください。まだ保存していません。",BAD)
                return
            try:change=self.file.save(lambda now:merge(base,mine,now))
            except Changed:
                note.say("同じ行が、ほかの所で変わりました。まだ保存していません。書いた文字はここに残っています。",BAD)
                return
            except Refused as exc:
                note.say(str(exc)+"書いた文字はここに残っています。",BAD)
                return
            top.destroy()
            if change:
                self.changes.append((change,"直接編集する前に戻しました。"))
                self.saved()
            self.load()
            self.say("保存しました。" if change else "変わった所はありません。",GOOD,*([("元に戻す",self.undo)] if change else []))
        ttk.Button(low,text="保存",style="Main.TButton",command=save).pack(side="right")
        ttk.Button(low,text="保存しないで閉じる",command=top.destroy).pack(side="right")
        def leave(*_):
            if text.edit_modified():
                top.lift()
                note.say("保存していない変更があります。",GOOD,("保存",save),("保存しないで閉じる",top.destroy))[0].focus_set()
            else:top.destroy()
            return "break"
        self.ask_lines=leave
        self.look.title(top)
        top.bind("<Escape>",leave)
        top.bind("<Return>",lambda event:event.widget.invoke() if event.widget.winfo_class()=="TButton" else None)
        top.protocol("WM_DELETE_WINDOW",leave)
        mark(self.bad)
        note.say(f"色の付いた行（{self.bad[0]}行目）が読めません。" if self.bad else "",BAD if self.bad else PLAIN)
        text.focus_set()

class WordBar:
    """The row under the body: mark a word, or correct it, and register it with one more action."""
    IDLE="字が違う時は、ダブルクリックで直して登録できます。"
    STAYS=6         # seconds: a confirmation can be read before the next word is offered

    def __init__(self,parent,editor,heard,glossary,tk,ttk,look,saved=lambda:None):
        """heard: a function that gives what the recogniser wrote into the body"""
        self.editor,self.heard,self.file,self.look_of,self.saved=editor,heard,glossary,look,saved
        self.now=None           # ("marked", word) or ("typed", (heard, written)): what is offered
        self.pairs=[]           # the corrections at the last look. A new one is offered before an older one
        self.refused=set()      # corrections that are not offered again
        self.asked=None         # what the user has been asked. The same button once more means yes
        self.agreed=set()
        self.done=None          # what the button takes back: (change of the file, the word, the corrections it was for)
        self.until=0
        self.due=None
        self.frame=ttk.Frame(parent,name="wordbar")
        self.frame.columnconfigure(0,weight=1)
        self.form=Form(self.frame,tk,ttk,look,self.register)
        # The two rows keep their places: the text above never moves when something is offered.
        self.form.frame.update_idletasks()
        self.frame.rowconfigure(0,minsize=self.form.frame.winfo_reqheight())
        line=ttk.Frame(self.frame)
        line.grid(row=1,column=0,sticky="ew")
        self.undo_button=ttk.Button(line,text="元に戻す",command=self.undo)
        self.no=ttk.Button(line,text="登録しない",command=self.refuse)
        # Nor does the button move when there are two lines to read.
        two=ttk.Label(line,text="\n",style="Dim.TLabel")
        ttk.Frame(line,height=max(self.undo_button.winfo_reqheight(),two.winfo_reqheight()),width=1).pack(side="right")
        two.destroy()
        self.told=self.IDLE
        self.hint,self.colour=ttk.Label(line,text=self.IDLE,style="Dim.TLabel"),"dim"
        self.hint.pack(side="left")
        look.follow(self.hint,lambda c:self.hint.configure(foreground=c[self.colour]))
        line.bind("<Configure>",lambda _:self.fit(),add="+")
        self.line=line
        self.form.written.trace_add("write",lambda *_:self.follow())
        for field in (self.form.a,self.form.b):
            field.bind("<FocusIn>",lambda event:event.widget.select_range(0,"end"),add="+")
            field.bind("<Escape>",lambda _:(self.refuse(),"break")[1])
        editor.bind("<Control-d>",lambda _:(self.go_there(),"break")[1])
        editor.bind("<Double-Button-1>",self.pick)
        # A word can also be pasted, or come from the input method: no key is released then.
        for event in ("<<Selection>>","<KeyRelease>","<<Modified>>"):editor.bind(event,lambda _:self.soon(),add="+")

    def fit(self):
        taken=sum(button.winfo_reqwidth()+6 for button in self.line.pack_slaves() if button is not self.hint)
        self.hint.configure(text=self.look_of.fold(self.told,13,max(160,self.line.winfo_width()-taken-10)))

    def say(self,text,colour=PLAIN):
        self.told=text.replace(" ","\u00a0")
        self.colour=colour
        self.hint.configure(foreground=self.look_of.c[colour])
        self.fit()

    def go_there(self):
        """Ctrl+D: the keyboard goes to the field that is asked for. It never goes there by itself."""
        self.look()
        if self.now:(self.form.go if self.first is None else (self.form.a,self.form.b)[self.first]).focus_set()

    def pick(self,event):
        editor=self.editor
        line,column=map(int,editor.index(f"@{event.x},{event.y}").split("."))
        found=word_at(editor.get(f"{line}.0",f"{line}.0 lineend"),column,self.file.rules())
        if found is None:return None
        editor.focus_set()
        editor.tag_remove("sel","1.0","end")
        editor.tag_add("sel",f"{line}.{found[0]}",f"{line}.{found[1]}")
        editor.mark_set("insert",f"{line}.{found[1]}")
        return "break"

    def soon(self):
        """After a pause: nothing is offered for a word that is half typed or half marked."""
        if self.due:self.editor.after_cancel(self.due)
        self.due=self.editor.after(600,self.look)

    def known(self,word):
        """The row that has written this word."""
        try:return next((e for e in entries(self.file.lines())[0] if not e.alone and fold(e.written)==fold(word)),None)
        except Refused:return None

    def corrected(self):
        """The words that were corrected in the body. Should this ever fail, a word can still be marked and registered."""
        try:return corrections(self.heard(),self.editor.get("1.0","end-1c"))
        except Exception:
            self.editor._root().report_callback_exception(*sys.exc_info())
            return []

    def look(self):
        """What to offer now: the marked word before a correction, and the newest correction before an older one."""
        self.due=None
        editor=self.editor
        if not editor.winfo_exists():return
        heard=self.heard()
        pairs=[p for p in self.corrected() if p not in self.refused and not self.useless(*p)]
        fresh=[p for p in pairs if p not in self.pairs]
        self.pairs=pairs
        marked=editor.get("sel.first","sel.last") if editor.tag_ranges("sel") else ""
        word=marked.strip()
        pair=next((p for p in pairs if p[1]==word),None)
        if word and pair is None:
            if re.search(r"[\n。、！？!?]",word) or len(word)>24 or not re.search(r"\w",word):
                self.rest("登録する時は、ことばだけを選んでください。")
                return
            self.place=(editor.index("sel.first"),editor.index("sel.last"))
            if self.now==("marked",word):return
            self.now=("marked",word)
            row=self.known(word)
            said="、".join(row.readings) if row else reading_of(word)
            if word in heard:       # the recogniser wrote it: the right spelling is asked
                if row:said="、".join(self.long(row))
                self.offer("右に正しい字を入れて、「登録」を押してください。",said,word,1)
                if row:self.filled=None         # its readings are the right ones, whatever is written
            elif row:self.offer(f"「{word}」は登録してあります。読みを足せます。",said,word,0)
            else:                   # the user wrote it: only the way to say it is asked
                self.offer("読みを確かめて、「登録」を押してください。" if said else "左に読みをひらがなで入れて、「登録」を押してください。",said,word,0)
            return
        left=self.until-time.monotonic()
        if left>0 and not self.now and not fresh and not pair:
            if pairs:self.due=editor.after(round(left*1000)+50,self.look)
            return
        if not pairs:
            if self.now:self.rest(self.IDLE)
            return
        shown=self.now[1] if self.now and self.now[0]=="typed" else None
        pair=pair or (fresh[-1] if fresh else shown if shown in pairs else pairs[-1])
        if pair!=shown:self.propose(pair,len(pairs)-1)

    @staticmethod
    def long(row):
        """The readings that another word can take over. One letter is said alone only."""
        return [r for r in row.readings if len(fold(r))>1]

    @staticmethod
    def useless(heard,written):
        """Fewer kanji, and the dictionary would not find the place: nothing to register. But かおりん for 香り can be found by its sound."""
        return (in_kana(written) and bool(_KANJI.search(heard)) and not nameable(heard) and not spelling(heard,(),written)
            and not (kana_name(written) and not _everyday(written) and _apart(heard,written)))

    def propose(self,pair,more):
        """Offer to register a correction. more: how many others wait"""
        old,new=pair
        by_dictionary,mine=self.known(old),self.known(new)
        if by_dictionary and fold(new) in map(fold,by_dictionary.readings):         # カエデ again for 花楓: here it was the tree
            self.refused.add(pair)
            return self.look()
        if mine and fold(old) in map(fold,mine.readings):
            self.refused.add(pair)
            self.rest(f"「{shorter(old,12)}」は登録してあります。{EVERYDAY if everyday([old]) else '前後の言葉によっては変えません。'}")
            return
        self.now=("typed",pair)
        first=None
        long=self.long
        if by_dictionary:
            said,hint="、".join(long(by_dictionary)),f"「{shorter(old,12)}」は辞書で直した字です。次から別の字にする時だけ、登録してください。"
        elif mine:
            said=likely_reading(old,new) if re.fullmatch("[ぁ-ゖァ-ヺー・ ]+",old) else (long(mine) or [likely_reading(old,new)])[0]
            hint=f"「{shorter(new,12)}」は登録してあります。「{shorter(old,12)}」と出た時も直すなら、登録してください。"
        else:
            said=likely_reading(old,new)
            hint="左の読みが違う時は、直してから登録してください。"
            if not said:first,hint=0,"左に読みをひらがなで入れて、「登録」を押してください。"
        self.offer(hint+(f"（ほかに{more}つ）" if more else ""),said,new,first)

    def offer(self,hint,said,written,first):
        """first: the field that the user has to fill or to look at. None: the button is enough"""
        self.first,self.asked,self.filled,self.done=first,None,None,None        # nothing follows while the fields are filled
        self.agreed.clear()
        self.undo_button.pack_forget()
        self.no.pack(side="right",before=self.hint)
        self.form.fill(said,written)
        self.filled=said
        for field in (self.form.a,self.form.b):field.selection_clear()
        self.form.frame.grid(row=0,column=0,sticky="ew",padx=(0,self.look_of.ends("Soft.TButton")))
        self.say(hint)

    def follow(self):
        """The reading follows the spelling that is typed: まいりん for 舞鈴, not まいすず. What the user has typed there stays."""
        if self.now and self.now[0]=="marked" and self.first==1 and self.form.said.get()==self.filled:
            self.filled=likely_reading(self.now[1],self.form.written.get().strip())
            self.form.said.set(self.filled)

    def rest(self,hint,colour=PLAIN):
        self.now=self.asked=None
        # The keyboard must not stay in a field that nobody sees.
        if str(self.frame.tk.call("focus","-lastfor",".")).startswith(str(self.frame)):self.editor.focus_set()
        for button in (self.undo_button,self.no):button.pack_forget()
        self.form.frame.grid_forget()
        self.say(hint,"dim" if hint==self.IDLE else colour)

    def refuse(self):
        if self.now and self.now[0]=="typed":self.refused.add(self.now[1])
        self.editor.tag_remove("sel","1.0","end")
        self.rest(self.IDLE)
        self.soon()

    def cancel(self):
        """Esc in the body takes back the mark or the offer first. -> was there one"""
        there=self.now is not None or bool(self.editor.tag_ranges("sel"))
        if there:self.refuse()
        return there

    def asks(self,key,text):
        """True: the question stands there now. The same button once more under it means yes."""
        if key in self.agreed:return False
        if self.asked==key:
            self.agreed.add(key)
            return False
        self.asked=key
        self.say(text,GOOD)
        return True

    def register(self):
        if self.now is None:return
        typed,marked=(self.now[1],None) if self.now[0]=="typed" else (None,self.now[1])
        heard=typed[0] if typed else marked if self.first==1 else ""
        readings,written=self.form.readings(),self.form.written.get().strip()
        row=self.known(written)
        wrong=problem(readings,written,False,row.readings if row else ())
        if wrong:
            self.say(wrong[0],BAD)
            (self.form.a,self.form.b)[wrong[1]].focus_set()
            return
        content=(tuple(readings),written)
        if heard==written and self.asks(("same",content),"字が同じままです。登録しますか？"):
            self.form.b.focus_set()
            return
        try:
            lines=self.file.lines()
            learnt=[] if heard==written else spelling(heard,lines,written)
            if (fold(heard) in map(fold,[*readings,*learnt]) and ordinary(heard,learnt,written)
                    and self.asks(("ordinary",content),f"これからは「{shorter(heard,12)}」も「{shorter(written,12)}」になります。登録しますか？")):return
            lost=taken(lines,[*readings,*learnt],written,False)
            if lost and self.asks((tuple(lost),content),taken_text(lost)+"変えて登録しますか？"):return
            change=self.file.save(lambda lines:add_word(lines,[*readings,*learnt],written,False))
        except (Refused,Changed) as exc:
            self.say(str(exc) or "辞書が変わりました。もう一度押してください。",BAD)
            return
        editor,fixed=self.editor,False
        there=editor.get(*self.place) if marked and written!=marked else ""
        if marked and there.strip()==marked:
            # One step for Ctrl+Z, not two.
            editor.edit_separator()
            automatic=editor.cget("autoseparators")
            editor.configure(autoseparators=False)
            editor.delete(*self.place)
            editor.insert(self.place[0],there.replace(marked,written))        # a blank that was marked with it stays
            editor.configure(autoseparators=automatic)
            editor.edit_separator()
            fixed=True
        # What has just been registered is not offered once more.
        text=editor.get("1.0","end-1c")
        pairs={p for p in self.corrected() if p[1]==written or p==typed}
        self.refused|=pairs
        editor.tag_remove("sel","1.0","end")
        same=text.count(heard) if len(heard)>1 and heard not in written else 0
        words="".join(f"「{shorter(r,12)}」" for r in [*readings[:3-len(learnt)],*learnt] if r!=written)
        rules=self.file.rules()
        note=said_alone(rules,readings,written) or (rarely(readings,written) if (not learnt or len(heard)<2) and not respelt(heard,written) else "") or self.stays(rules,heard,written,learnt,text)
        self.rest((f"登録しました。次から{words+'を' if words else ''}「{shorter(written,12)}」と書きます。"+note if change else "もう登録してあります。")+
                  ("本文の1か所を直しました。" if fixed else "")+(f"本文に「{shorter(heard,12)}」があと{same}か所あります。" if same else ""),GOOD)
        if change:
            self.done=(change,written,pairs)
            self.undo_button.pack(side="right")
            self.fit()
            self.until=time.monotonic()+self.STAYS
            self.saved()
        self.soon()

    def stays(self,rules,heard,written,learnt,text):
        """Would the same sentence come out wrong once more? One kanji, two letters and some everyday words are not learnt."""
        if not heard or heard==written:return ""
        for sentence in re.findall("[^。！？!?\n]+[。！？!?]*",self.heard()):
            if heard in sentence and text.count(sentence)<self.heard().count(sentence) and rules.apply(sentence,(),True)[0].count(written)<=sentence.count(written):
                return f"「{shorter(heard,12)}」と出た時は、"+("前後の言葉によっては変わりません。" if learnt else "変わらないことがあります。")
        return f"「{heard}」と出た時は、名前と分かる時だけ変えます。" if learnt and len(heard)<2 and plain(heard) and not same_word(heard,written) else ""

    def undo(self):
        """Take back this registration, and nothing that was registered elsewhere since then."""
        if self.done is None:return
        change,written,pairs=self.done
        try:done=self.file.undo(change)
        except Refused as exc:
            self.say(str(exc),BAD)
            return
        except Changed:
            self.rest("その後の変更と重なるため、戻せませんでした。辞書を開いて確かめてください。",BAD)
            return
        self.done,self.until=None,0
        if self.due:self.editor.after_cancel(self.due)
        self.rest(f"「{shorter(written,12)}」の登録を取り消しました。本文はそのままです。")
        # The user may want to register the same correction another way.
        self.refused-=pairs
        self.pairs=[p for p in self.pairs if p not in pairs]
        self.due=self.editor.after(2500,self.look)
        if done:self.saved()

# ---- the shortcuts ----

ALT,CTRL,SHIFT=1,2,4        # as Windows counts them
ACTIONS=(("enter","入れる"),("listen","聞き取りを始める・止める"),("stop","聞き取りを止める"),("clear","消す"))
KEYS={"enter":(CTRL|ALT,0x79),"listen":(CTRL|ALT,0x77),"stop":(CTRL|ALT,0x78),"clear":None}
_KEY_NAMES={0x13:"Pause",0x91:"ScrollLock",0x1c:"変換",0x1d:"無変換",0x0d:"Enter",0x20:"Space",0x21:"PageUp",0x22:"PageDown",0x23:"End",0x24:"Home",
            0x25:"←",0x26:"↑",0x27:"→",0x28:"↓",0x2d:"Insert",0x2e:"Delete",0x6a:"テンキー*",0x6b:"テンキー+",0x6d:"テンキー-",0x6e:"テンキー.",0x6f:"テンキー/",
            **{0x70+i:f"F{i+1}" for i in range(24)},**{0x60+i:f"テンキー{i}" for i in range(10)},**{i:chr(i) for i in (*range(0x30,0x3a),*range(0x41,0x5b))}}
# They write nothing. So they may stand alone.
_ALONE={0x13,0x91,0x1c,0x1d,*range(0x70,0x88)}
def _one_key(code):
    if code in _KEY_NAMES:return _KEY_NAMES[code]
    if 0xba<=code<=0xe2:        # these are elsewhere on another keyboard
        try:sign=chr(C.WinDLL("user32").MapVirtualKeyW(code,2)&0x7fff)
        except (OSError,AttributeError):return ""
        return sign if sign.isprintable() and not sign.isspace() else ""
    return ""
def key_name(key):
    """Ctrl+Alt+F10"""
    if key is None:return "なし"
    return "+".join([name for bit,name in ((CTRL,"Ctrl"),(ALT,"Alt"),(SHIFT,"Shift")) if key[0]&bit]+[_one_key(key[1])])
def key_trouble(key):
    """Why this key cannot work in every window. Empty: it can"""
    held,code=key
    if code==0x7b or not _one_key(code):return "このキーは使えません。別のキーを押してください。"        # Windows keeps F12 for itself
    if code==0x73 and held&(CTRL|ALT) and held&(CTRL|ALT)!=CTRL|ALT:return "ウィンドウを閉じるキーなので使えません。別のキーを押してください。"
    if code not in _ALONE and bin(held).count("1")<2:return "Ctrl、Alt、Shift のうち2つと一緒に押してください。F1〜F11 は、そのままでも使えます。"
    return ""

class Over:
    """The window that was in front when a key was pressed"""
    def __init__(self,top):self.top=top

class Keys:
    """The shortcuts that work in every window. They belong to a thread of their own: Tk would take their messages away.
    now: which key does what. has: those that Windows has given"""
    FIRST=41
    def __init__(self,api,now,told,front):
        """told: gets, from that thread, ("key", what it does, when it was pressed, over which window) or ("keys", those that another program has, of which keys)"""
        self.api,self.now,self.told,self.front,self.has=api,dict(now),told,front,{}
        self.resting=False
        self.changed=threading.Event()

    def use(self,now=None):
        """From now on these. The answer comes by told."""
        if now is not None:self.now=dict(now)
        self.resting=False
        self.changed.set()

    def rest(self):
        """Every key reaches the window in front: one of them is being chosen."""
        self.resting=True
        self.changed.set()

    def run(self,over):
        msg=W.MSG()
        self.api.PeekMessageW(C.byref(msg),None,0,0,0)
        self.changed.set()
        try:
            while not over.wait(0.02):
                if self.changed.is_set():
                    self.changed.clear()
                    self.take()
                while self.api.PeekMessageW(C.byref(msg),W.HWND(-1),WM_HOTKEY,WM_HOTKEY,1):
                    if 0<=msg.wParam-self.FIRST<len(ACTIONS):self.told(("key",ACTIONS[msg.wParam-self.FIRST][0],time.monotonic(),self.front()))
        finally:self.let_go()

    def let_go(self):
        for i,(action,_) in enumerate(ACTIONS):
            if action in self.has:self.api.UnregisterHotKey(None,self.FIRST+i)
        self.has={}

    def take(self):
        self.let_go()
        if self.resting:return
        now,has=self.now,{}
        for i,(action,_) in enumerate(ACTIONS):
            key=now.get(action)
            if key is not None and self.api.RegisterHotKey(None,self.FIRST+i,NOREPEAT|key[0],key[1]):has[action]=key
        self.has=has
        self.told(("keys",[action for action,key in now.items() if key is not None and action not in has],now))

class SignalsWindow:
    """What enters a text without the mouse: words, and keys. Every change counts at once."""
    PRESS="新しいキーを押してください。使わない時は Delete、やめる時は Esc を押します。"
    TOLD={"wait":"少し待ってください。始まったら、ここでお知らせします。","say":"合図の言葉だけを言ってください。4秒で終わります。","write":"聞いた言葉を文字にしています…"}
    def __init__(self,top,tk,ttk,look,room,keys,save,hear,drop):
        """room: the free part of the screen. save: (what, value) -> was it written? hear: begins to listen for the words, or ends that. drop: ends it"""
        self.top,self.ttk,self.look,self.room,self.keys,self.save,self.hear,self.drop=top,ttk,look,room,keys,save,hear,drop
        self.choosing=None              # what gets another key now
        self.trying=None                # (what, the keys before): Windows has not answered yet
        self.missing=()
        self.said=""                    # as the recogniser has written it
        self.hearing=None               # wait, say, write: how far the recording of the words is
        px=look.px
        top.title("合図とキー")
        top.resizable(False,False)
        edge=dict(padx=(px(look.EDGE),px(look.EDGE-look.WORD)))
        ttk.Frame(top,width=min(px(520),room[2]-room[0]-40),height=1).pack()
        notes=[]
        def head(title,note,above):
            ttk.Label(top,text=title,style="Text.TLabel").pack(anchor="w",padx=px(look.EDGE),pady=(px(above),0))
            notes.append(ttk.Label(top,text=note,style="Dim.TLabel",wraplength=px(520)-2*px(look.EDGE)))
            notes[-1].pack(anchor="w",padx=px(look.EDGE),pady=(px(2),px(6)))
        head("声の合図","本文のあとに言うと、その文を欄へ入れます。送信はしません。",16)
        self.list=ttk.Frame(top,name="signals")
        self.list.pack(fill="x",**edge)
        self.list.columnconfigure(0,weight=1)
        line=ttk.Frame(top)
        line.pack(fill="x",pady=(px(8),0),**edge)
        line.columnconfigure(0,weight=1)
        self.words=tk.StringVar(top)
        self.entry=ttk.Entry(line,name="signal",textvariable=self.words,width=8,font=look.font(15))
        self.entry.grid(row=0,column=0,sticky="ew")
        self.entry.bind("<Return>",lambda _:(self.register(),"break")[1])
        self.say_button=ttk.Button(line,text="話して入れる",command=self.listen)
        self.say_button.grid(row=0,column=1,padx=(px(4),0))
        self.go=ttk.Button(line,text="登録",style="Soft.TButton",command=self.register)
        self.go.grid(row=0,column=2,padx=(px(4),look.ends("Soft.TButton")))
        head("キー","打聞を開いている間、ここのキーは、ほかのソフトでは使えません。",20)
        lines=ttk.Frame(top,name="keys")
        lines.pack(fill="x",**edge)
        lines.columnconfigure(0,weight=1)
        self.key_buttons={}
        for i,(action,title) in enumerate(ACTIONS):
            ttk.Label(lines,text=title,style="Say.TLabel").grid(row=i,column=0,sticky="w")
            self.key_buttons[action]=button=ttk.Button(lines,command=lambda action=action:self.choose(action))
            button.grid(row=i,column=1,sticky="e",pady=px(1))
        # The keyboard is here while a key is chosen: a button would take the blank for a press.
        self.catcher=tk.Frame(top,width=1,height=1,takefocus=False,borderwidth=0,highlightthickness=0)
        look.follow(self.catcher,lambda c:self.catcher.configure(background=c["ground"]))
        self.catcher.pack()
        self.catcher.bind("<KeyPress>",self.pressed)
        self.catcher.bind("<FocusOut>",lambda _:self.stop_choosing())
        self.note=Note(top,ttk,look,lambda:self.entry)
        self.note.frame.pack(fill="x",pady=(px(8),0),**edge)
        low=ttk.Frame(top)
        low.pack(fill="x",pady=(px(4),px(20)),**edge)
        ttk.Button(low,text="閉じる",command=self.close).pack(side="right")
        top.bind("<Escape>",lambda _:self.close())
        top.bind("<Return>",lambda event:event.widget.invoke() if event.widget.winfo_class()=="TButton" else None)
        top.protocol("WM_DELETE_WINDOW",self.close)
        top.bind("<Configure>",self.settle,add="+")
        self.style="TButton"            # of the rows
        self.fill()
        self.show_keys()
        self.note.say("")
        top.update_idletasks()
        left,upper,right,lower=room
        # Large letters on a low screen: every signal that may still come has to find room.
        if top.winfo_reqheight()+px(40)+(SIGNALS.MOST-len(SIGNALS.phrases))*(self.list.winfo_reqheight()//len(SIGNALS.phrases))>lower-upper:
            self.style="Low.TButton"
            for note in notes:note.pack_forget()
            low.pack_configure(pady=(px(2),px(8)))
            for button in self.key_buttons.values():button.configure(style=self.style)
            self.fill()
            top.update_idletasks()
        top.geometry(f"+{max(left,(left+right-top.winfo_reqwidth())//2)}+{max(upper,upper+(lower-upper-top.winfo_reqheight()-30)//2)}")
        self.entry.focus_set()
        look.title(top)

    def settle(self,event):
        """One more line may not push the last one off the screen."""
        if event.widget is not self.top or not self.top.winfo_viewable():return
        low=max(self.room[1],self.room[3]-event.height-self.look.px(40))
        if self.top.winfo_y()>low:self.top.geometry(f"+{self.top.winfo_x()}+{low}")

    # the words

    def fill(self):
        for old in self.list.winfo_children():old.destroy()
        several=len(SIGNALS.phrases)>1
        for i,one in enumerate(SIGNALS.phrases):
            ttk_label=self.ttk.Label(self.list,text=f"「{one}」",style="Say.TLabel",wraplength=self.look.px(360))
            ttk_label.grid(row=i,column=0,sticky="w",pady=self.look.px(1))
            # One has to stay.
            button=self.ttk.Button(self.list,text="消す",style=self.style,command=lambda one=one:self.remove(one))
            button.grid(row=i,column=1,sticky="e")
            if not several:button.state(["disabled"])

    def change(self,phrases,told,colour=PLAIN,*buttons):
        SIGNALS.set(phrases)
        if not self.save("signals",list(SIGNALS.phrases)):told+="設定は保存できませんでした。"
        self.fill()
        self.note.say(told,colour,*buttons)

    def register(self):
        self.stop_choosing()
        words=signal_text(self.words.get())
        wrong=SIGNALS.trouble(words)
        if wrong:
            self.note.say(wrong,BAD)
            self.entry.focus_set()
            return
        if ok_said(words):words=FIRST_SIGNAL
        self.words.set("")
        # The one that the user has just chosen is told on the screen from now on.
        self.change((words,*[one for one in SIGNALS.phrases if signal_sound(one)!=signal_sound(words)]),f"「{words}」を合図にしました。"+("英字や数字の言葉は、「話して入れる」で入れたほうが確実です。" if re.search("[0-9a-z]",re.sub("ok(?:ay)?","",unicodedata.normalize("NFKC",words).casefold())) and words!=self.said
                    else "文の終わりにもよく言う言葉は、文の一部と取り違えることがあります。" if _COMMON.match(words)
                    else "短い言葉は、聞き違いで入らないことがあります。" if signal_letters(words)<6 else ""))
        self.entry.focus_set()

    def remove(self,words):
        self.stop_choosing()
        before=SIGNALS.phrases
        if len(before)<2 or words not in before:return
        self.change([one for one in before if one!=words],f"「{words}」を合図から外しました。",PLAIN,("元に戻す",lambda:self.change(before,"元に戻しました。")))

    def listen(self):
        self.stop_choosing()
        self.note.say("")
        self.hear()

    def listening(self,how):
        if how==self.hearing:return
        self.hearing=how
        self.stop_choosing()
        self.say_button.configure(text="やめる" if how else "話して入れる")
        self.go.state(["disabled" if how else "!disabled"])
        if how:self.note.say(self.TOLD[how])
        elif self.note.text in [one.replace(" ","\u00a0") for one in self.TOLD.values()]:self.note.say("")

    def heard(self,text):
        """What the recogniser has made of the words. As it writes them now it will write them later."""
        self.stop_choosing()
        self.listening(None)
        if text is None:return self.note.say(CUT_OFF,BAD)
        words=signal_text(text)
        if not words:return self.note.say("聞き取れませんでした。もう一度「話して入れる」を押して、言ってください。",BAD)
        if voice_ok(text):return self.note.say(f"「{words}」と聞こえました。もう合図になっています。")
        self.words.set(words)
        self.said=words
        wrong=SIGNALS.trouble(words)
        self.note.say(f"「{words}」と聞こえました。"+(wrong or "合図にする時は「登録」を押してください。"),BAD if wrong else PLAIN)
        self.entry.focus_set()

    # the keys

    def show_keys(self):
        for action,button in self.key_buttons.items():
            key=self.keys.now.get(action)
            button.configure(text="キーを押す…" if self.choosing==action else key_name(key)+("（ほかで使用中）" if key is not None and action in self.missing else ""))

    def choose(self,action):
        if self.choosing==action or self.trying:return self.stop_choosing()
        self.choosing=action
        self.keys.rest()
        self.show_keys()
        self.note.say(self.PRESS)
        self.catcher.focus_set()

    def stop_choosing(self):
        if self.choosing is None:return
        action,self.choosing=self.choosing,None
        self.keys.use()
        self.show_keys()
        self.note.say(self.TOLD.get(self.hearing,""))
        if self.top.focus_get() is self.catcher:self.key_buttons[action].focus_set()

    def pressed(self,event):
        """The next key is the new one."""
        if self.choosing is None:return None
        code=event.keycode
        if code==0xe5:      # The input method has taken it, and Windows still knows which one it was.
            try:code=next(k for k in _KEY_NAMES if self.keys.api.GetAsyncKeyState(k)&0x8000)
            except (StopIteration,AttributeError):return "break"
        if code in (0x10,0x11,0x12,0x14,0x5b,0x5c,*range(0xa0,0xa6)):return "break"       # there is more to come
        held=(CTRL if event.state&4 else 0)|(ALT if event.state&0x20000 else 0)|(SHIFT if event.state&1 else 0)
        action=self.choosing
        if not held and code==0x1b:self.stop_choosing()
        elif not held and code in (8,0x2e):self.give(action,None)
        else:
            key=held,code
            wrong=key_trouble(key)
            other=next((title for name,title in ACTIONS if name!=action and self.keys.now.get(name)==key),None)
            if wrong or other:self.note.say(wrong or f"{key_name(key)} は「{other}」で使っています。別のキーを押してください。",BAD)
            else:self.give(action,key)
        return "break"

    def give(self,action,key):
        before=dict(self.keys.now)
        self.choosing=None
        self.trying=action,before
        self.keys.use({**before,action:key})
        self.show_keys()
        self.key_buttons[action].focus_set()

    def keys_there(self,missing):
        """Windows has answered. missing: the keys that another program has"""
        self.missing=missing
        if self.trying:
            (action,before),self.trying=self.trying,None
            key,title=self.keys.now.get(action),dict(ACTIONS)[action]
            if action in missing:
                self.missing=[one for one in missing if one!=action]
                self.keys.use(before)
                self.note.say(f"{key_name(key)} は、ほかのソフトが使っています。別のキーを選んでください。",BAD)
            else:
                kept=self.save("keys",{name:list(one) if one else None for name,one in self.keys.now.items()})
                self.note.say((f"「{title}」のキーを、{key_name(key)} にしました。" if key else f"「{title}」のキーを、なしにしました。")+("" if kept else "設定は保存できませんでした。"))
        self.show_keys()

    def close(self):
        self.stop_choosing()
        self.drop()
        self.top.destroy()

def main():
    if os.name != "nt":
        sys.exit("Windows 専用です。")
    data=data_folder()
    data.mkdir(parents=True,exist_ok=True)
    alone=only_one(data)        # held until the end
    if alone is None:return
    import tkinter as tk
    from tkinter import ttk
    windows=Windows()
    api=windows.api
    ui=tk.Tk();ui.title("打聞")
    ui.attributes("-topmost",True)
    config=data/"settings.json"
    # Another program has the settings, a backup for example. Without them the words and the keys of the user would be missing.
    until=time.monotonic()+5
    while settings(config).get("unread") and time.monotonic()<until:pass
    rescue=Rescue(data/"rescue.bin")
    look=Look(ui,tk,ttk,get_colour(config))
    look.build()
    px=look.px
    ui.configure(background=look.c["ground"])
    ui.iconphoto(True,*look.signs)
    # The window is a small strip while the user talks and looks at other windows.
    # It is large while there is a text to check, or while the settings are open.
    # home: where the user has the upper right corner of the window: the microphone stays there when the window grows.
    # low: the strip stands on the taskbar, whatever its height, and the large window grows upwards from there.
    # down: so does the large window at the place that the user gave it.
    # placed, given: where it was put, and how large.
    # size, corner: what the user made of the large window by its edges, and where it was then.
    # held: when the user last had its title or an edge in the hand. let_go: what came of that has not been looked at yet. hand: where the window was in the hand.
    # flat: it is the strip now, one low row without a title. stands: where the words and the small line are in it.
    # changed: when other buttons came under the mouse. pressed: where a button was pressed, and whether in the large window, as long as the mouse is still there.
    # manual: made small with the button. works: the user has clicked or typed in the large window.
    # typed: the keyboard was in the body when the window became small.
    # voice: which of the two messages was written last, see message.
    # full, rows: the words of the strip, and the same in rows. news, until: a message instead of the words.
    # at, moved: where the mouse is and when it got there.
    view={"key":None,"large":False,"home":None,"low":True,"placed":None,"given":None,"size":None,"corner":None,"down":False,"held":0.0,"let_go":False,"hand":None,"changed":0.0,"pressed":None,"flat":True,"stands":None,"alone":False,"back":False,"room":False,"held_low":None,"swapped":0.0,
          "manual":False,"works":False,"typed":False,"full":"","rows":[],"two":"","news":False,"until":0.0,"at":None,"moved":0.0,"voice":"status","told":0.0}
    def area(window=None,at=None):
        return windows.work_area(window,at) or (0,0,ui.winfo_screenwidth(),ui.winfo_screenheight()-40)
    def rim():
        """What Windows adds to the size of a window: at both sides together, and above and below together."""
        return 2*side,above+side
    def lowest(bottom,height):
        """Where a window of this height ends at the lower edge. On the taskbar the frame that nobody sees goes beyond it."""
        return bottom-height-rim()[1]+(seen[2] if view["low"] else 0)
    # The letters grow with the scale of the display. The rows of buttons have to hold them.
    strip_width,settings_width,large_width=map(px,(SMALL_WIDTH,SETTINGS_WIDTH,LARGE_WIDTH))
    def first_place():
        """Until the user puts it elsewhere, the strip stands in the middle of the screen. It is so low that the field of a chat stays free."""
        return (ui.winfo_screenwidth()+strip_width)//2-px(8),area()[3]
    kept=get_place(config)
    left,top,right,bottom=area(at=kept and (kept[0]-strip_width//2,kept[1]))
    view["home"],view["low"]=(kept[:2],kept[2]) if kept else (first_place(),True)
    ui.geometry(f"{strip_width}x{px(SMALL_HEIGHT)}+{max(left-px(8),min(view['home'][0],right-px(8))-strip_width)}+{max(top-px(31),min(bottom if view['low'] else view['home'][1],bottom-px(SMALL_HEIGHT)-px(31)))}")
    look.title(ui)          # shows the window, so only now
    ui.update_idletasks()
    review_hwnd=api.GetAncestor(ui.winfo_id(),2)
    # Asked once: Tk is late with it while a window changes. seen: how much of the frame of a whole window nobody sees
    side,above=windows.edges(review_hwnd) or (px(8),px(31))
    seen=windows.hidden_rim(review_hwnd)
    def cut(width,height):
        """Only the row itself is to be seen, not what Windows puts around it. Without a size: the whole window again"""
        windows.crop(review_hwnd,(side,above,width,height) if width else None,px(6))
    cut(strip_width,px(SMALL_HEIGHT))
    look.follow(ui,lambda c:ui.configure(background=c["high" if view["flat"] else "ground"]))
    from collections import deque
    last_approved=""
    unchecked=deque(maxlen=8)
    rescued=[]          # of a run that ended suddenly. Later texts do not push them out
    news=deque()        # what the user should read once the program is ready, one after the other
    status=tk.StringVar(value="準備しています。もう少しで話せます。")
    status.trace_add("write",lambda *_:view.update(news=True,voice="status"))
    picked=tk.StringVar()
    # What it says, the words to press, and the microphone. They stay where they are when the text comes out below.
    # Where they stand is told by shape: in the strip in one low row, with the microphone first.
    bar=ttk.Frame(ui,name="bar")
    bar.pack(fill="x")
    said=ttk.Frame(bar)
    # shown: all of the line, for whoever reads it as one. Its first sentence is the statement, the rest is smaller.
    shown,first,rest=(tk.StringVar(name=n) for n in ("shown","shown_first","shown_rest"))
    status_label=ttk.Label(said,name="note",textvariable=first,style="Text.TLabel")
    status_label.pack(anchor="w")
    rest_label=ttk.Label(said,name="rest",textvariable=rest,style="Sub.TLabel")
    foot=tk.StringVar(name="foot")
    foot_label=ttk.Label(bar,name="foot",textvariable=foot,style="Sub.TLabel")
    commands=ttk.Frame(bar)
    # From the right, so that the last one never moves. The first one is there only together with a text.
    sizer=ttk.Button(commands,text="本文を開く",command=lambda:sizer_click())
    pages=(ttk.Button(commands,text="設定",command=lambda:toggle_settings()),ttk.Button(commands,text="辞書",command=lambda:open_dictionary()))
    for word in pages:
        word.pack(side="right")
        word.bind("<ButtonPress-1>",lambda event:unmeant(event))
    # The strip has no title, so it has these itself.
    marks=look.draw(look.marks)
    title=[ttk.Button(commands,text=text,image=(plain,"active",over),compound="image",command=command,takefocus=False,style="Sign.TButton")
           for text,(plain,over),command in zip(("閉じる","最小化"),marks[::-1],(lambda:close(),lambda:ui.iconify()))]
    def same_spot(event,large):
        """The last press was here as well, but the window had its other size then: large, or that of the strip."""
        last=view["pressed"]
        return bool(last) and last[2]==large and max(abs(event.x_root-last[0]),abs(event.y_root-last[1]))<=px(8)
    def unsure(event):
        """入れる stood here a moment ago. Whoever has pressed that twice does not want to close the program."""
        if time.monotonic()-view["changed"]>=0.6 and not same_spot(event,True):return None
        view["pressed"]=None
        return "break"
    for word in title:word.bind("<ButtonPress-1>",unsure)
    sizer.bind("<ButtonPress-1>",lambda event:unmeant(event) if view["flat"] else None)
    review_slot=ttk.Frame(ui)
    # A text field that was never laid out is one pixel wide: every letter is a line of its own, and a long
    # sentence stops the window for seconds. So the place of the body gets its size before the first use.
    review_slot.place(x=9000,y=0,width=large_width,height=600)
    ui.update_idletasks()
    review_slot.place_forget()
    # What the window says now. head: the statement, or the last rows of the words. more: the rest of it, small.
    line={"head":"","more":"","after":"","text":"","words":False,"room":px(200),"width":strip_width,"tail":(None,0,""),"fits":None,"ink":"ink","beside":""}
    look.follow(status_label,lambda c:status_label.configure(foreground=c[line["ink"]]))
    def lay():
        """Put it into rows. The first one has its place, whatever comes below: only a third one makes it begin higher."""
        head=line["head"] if line["words"] else look.fold(line["head"],*((13,line["room"]) if view["flat"] else (15,line["room"])))
        more=look.fold(line["more"],12 if view["flat"] else 13,line["room"])
        first.set(head)
        rest.set(more)
        if more and not rest_label.winfo_manager():rest_label.pack(anchor="w")
        elif not more and rest_label.winfo_manager():rest_label.pack_forget()
        rest_label.pack_configure(pady=(0 if view["flat"] else px(2),0)) if more else None
        if not view["flat"]:said.grid_configure(pady=(px(10) if head.count("\n")+(more.count("\n")+1 if more else 0)<2 else 0,0))
    def wrap(width=None):
        """The room for the words in a window of this width. In the strip the buttons stand in the same row, or while somebody speaks where the text goes.
        -> has it changed"""
        line["width"]=width or line["width"]
        beside=0
        if view["flat"]:
            if commands.winfo_manager():beside=sum(w.winfo_reqwidth() for w in commands.pack_slaves())+px(6)
            elif line["beside"]:beside=look.measure(line["beside"],12)+px(18)
        room=line["width"]-px(SMALL_MARGIN if view["flat"] else MARGIN)-beside
        if room==line["room"]:return False
        line["room"]=room
        lay()
        return True
    ui.bind("<Configure>",lambda event:wrap(event.width) if event.widget is ui and event.width>1 else None,add="+")
    def hold():
        """The microphone and the buttons stay at the edge of the strip that stays. A long message grows away from them."""
        view["held_low"]=low=view["low"]
        inside=2*(px(SMALL_HEIGHT/2)-1)
        hidden=not commands.winfo_manager()
        for part,column,side_of,beside in ((power,0,"",(0,px(8))),(commands,2,"e",0)):
            free=max(0,(inside-(part.winfo_reqheight() if part is power else max(w.winfo_reqheight() for w in part.pack_slaves())))//2)
            part.grid(row=0,column=column,rowspan=2,sticky=("s" if low else "n")+side_of,padx=beside,pady=(0,free) if low else (free,0))
        if hidden:commands.grid_remove()
    def shape(flat):
        """The same few things as one low row, or as the upper part of the large window."""
        view.update(flat=flat,stands=None)
        ui.configure(background=look.c["high" if flat else "ground"])
        shown_now=bool(commands.winfo_manager())
        bar.configure(padding=(px(6),0,px(4),0) if flat else (px(32),px(8),px(29),px(4)))
        bar.pack_configure(padx=int(flat),pady=int(flat))
        for i in (0,1):
            bar.rowconfigure(i,weight=int(flat),minsize=px(SMALL_HEIGHT/2)-1 if flat else px(64) if i==0 else sizer.winfo_reqheight())
            bar.columnconfigure(i,weight=int(i==flat))
        status_label.configure(style="Line.TLabel" if flat else "Text.TLabel")
        for label in (rest_label,foot_label):label.configure(style="Under.TLabel" if flat else "Sub.TLabel")
        for word in (*pages,sizer):word.configure(style="Slim.TButton" if flat else "TButton")
        if flat:
            hold()
            for word in title:word.pack(side="right",before=commands.pack_slaves()[0])
            title[0].pack(before=title[1])
        else:
            power.grid(row=0,column=2,rowspan=2,sticky="n",padx=(px(16),0),pady=(px(19),0))
            said.grid(row=0,column=0,rowspan=1,columnspan=2,sticky="new",pady=0)
            foot_label.grid(row=1,column=0,rowspan=1,sticky="w",padx=0)
            commands.grid(row=1,column=1,rowspan=1,sticky="e")
            there=[*pages,*([sizer] if sizer.winfo_manager() else [])]
            for word in (*title,*there):word.pack_forget()
            for word in there:word.pack(side="right")
        if not shown_now:commands.grid_remove()
        sounding["shown"]=None
        render_mic()
        if flat:hold()          # now that everything has its size
        stand()
        wrap()
        lay()
    def stand():
        """In the strip: a small line stands below the words. When somebody speaks on they need both rows, and it goes to the right. The first row stays."""
        if not view["flat"]:return
        both=line["words"] and "\n" in first.get()
        text,beside=bool(foot.get()),both and not commands.winfo_manager()
        below=text and not both
        if view["stands"]==(text,beside,below):return
        view["stands"]=text,beside,below
        said.grid(row=0,column=1,rowspan=1 if below else 2,columnspan=1,sticky="sw" if below else "w",pady=0)
        if below:foot_label.grid(row=1,column=1,rowspan=1,sticky="nw",padx=0)
        elif text and beside:foot_label.grid(row=0,column=2,rowspan=2,sticky="e",padx=(px(8),px(10)))
        else:foot_label.grid_remove()
    def unmeant(event):
        """The window has just changed: the press was meant for what stood here before, as the second one of a double click."""
        return "break" if time.monotonic()-max(view["changed"],view["swapped"] if event.widget in (sizer,*pages) else 0)<0.4 else None
    def pressed(event):
        view["pressed"]=(event.x_root,event.y_root,bool(review_slot.winfo_manager())) if getattr(event.widget,"winfo_class",str)()=="TButton" else None
    # Without a title the strip is taken where it has no button.
    for part in (bar,said,status_label,rest_label,foot_label):part.bind("<ButtonPress-1>",lambda _:windows.grab(review_hwnd) if view["flat"] else None)
    def works(event):
        # A click or a key in the large window. Its title does not count, nor a key of a shortcut.
        if review_slot.winfo_manager() and not str(event.keysym).startswith(("Control","Alt","Shift","Win")):view["works"]=True
    # Tk calls only one of two for the same press: the one that says which button. So there is one for both.
    ui.bind("<ButtonPress>",lambda event:(pressed(event),works(event))[1],add="+")
    ui.bind("<KeyPress>",works,add="+")
    pause_ui=tk.StringVar(value=f"{get_pause(config):g}秒")
    def pause():
        return float(pause_ui.get().rstrip("秒"))
    # The settings have a window of their own, so that the microphone can be seen while one is chosen.
    panel=tk.Toplevel(ui)
    panel.withdraw()
    panel.title("設定")
    panel.transient(ui)
    panel.resizable(False,False)
    room=area()[3]-area()[1]
    sheet=ttk.Frame(panel,padding=(px(look.EDGE-look.WORD),px(12 if room>px(560) else 4),px(look.EDGE-look.WORD),px(20 if room>px(560) else 8)))
    sheet.pack(fill="both",expand=True)
    def setting(title,note=None,high=38):
        """One line: its name at the left, and what this gives, for the control, at the right."""
        line=ttk.Frame(sheet)
        # As much between two settings with a small line as between two without.
        line.pack(fill="x",pady=px(12 if note else 5),padx=(px(look.WORD),0))
        line.rowconfigure(0,minsize=px(high if room>px(560) else min(high,33)))
        line.columnconfigure(0,weight=1)
        names=ttk.Frame(line)
        names.grid(row=0,column=0,sticky="w")
        ttk.Label(names,text=title,style="Text.TLabel").pack(anchor="w")
        if note:
            options=dict(textvariable=note) if isinstance(note,tk.StringVar) else dict(text=note)
            ttk.Label(names,style="Dim.TLabel",wraplength=px(320),**options).pack(anchor="w")
        return line
    ttk.Frame(sheet,width=settings_width-2*px(look.EDGE-look.WORD),height=1).pack()
    setting("マイク",high=20).pack_configure(pady=(px(10),0))
    # A row of its own: the names that Windows gives are long.
    def room_for_names():
        """The list is as wide as its longest name."""
        more=max([look.measure(name,13) for name in box.cget("values")] or [0])+px(40)-box.winfo_width()
        more=max(0,min(more,box.winfo_rootx()-area(panel.winfo_id())[0]))
        look.theme.configure("Names.TCombobox",postoffset=(-more,0,more,0))
    box=ttk.Combobox(sheet,textvariable=picked,state="disabled",font=look.font(13),style="Names.TCombobox",postcommand=room_for_names);box.pack(fill="x",pady=(0,px(4)))
    def choice_is_back():
        """The microphone of the settings is used: nothing is to be said about another one any more."""
        if OTHER_MIC in news:
            news.remove(OTHER_MIC)
            states.pop("told",None)
        if status.get()==OTHER_MIC:status.set(mic_text() if states["phase"]=="listen" else READY if states["enabled"] else MIC_OFF)
    def microphone_chosen(_=None):
        """It is used from now on, and at the next start."""
        if states["phase"] in ("enrolling","embedding"):cancel_enrollment()
        end_recording()
        for key in ("mic_bad","awaiting"):states.pop(key,None)
        mics.update(last=picked.get(),real=picked.get(),key="",count=0,standin="")
        choice_is_back()
        status.set("マイクを変えました。")
        try:save_setting(config,"microphone","" if picked.get()==USUAL else picked.get())
        except OSError:status.set("マイクを変えました。設定は保存できなかったので、次は選び直してください。")
    box.bind("<<ComboboxSelected>>",microphone_chosen)
    # listed: what Windows had when the list was made. there: the same a moment ago. last: the microphone in use, real: what it is called.
    # key, count: how it is found in both. silent: those that have stopped sending, and when. standin: another one would be better.
    # known: those that were there when it was opened, and since then. again: the sound library has failed and is tried again then.
    mics={"listed":None,"there":None,"last":"","real":"","key":"","count":0,"silent":[],"standin":"","known":set(),"again":0.0}
    glancing=threading.Lock()
    def glance():
        with glancing:
            there=microphones_there()
            if there is not None:mics["there"]=there
        return there
    def is_there(there):
        """Has Windows still got the microphone in use?"""
        return there is None or not mics["key"] or sum(name==mics["key"] for name,_ in there[0])>=mics["count"]
    def order(new=(),careful=False):
        """What decides between the microphones, as it is now. -> a function of their list"""
        now,last,there,real,better=time.monotonic(),mics["last"],mics["there"],mics["real"] or get_microphone(config),mics["standin"]
        silent=[name for name,since in mics["silent"] if now-since<30]
        never={name for name in silent if silent.count(name)>1}
        # The usual one of Windows is another one now. It may be an empty socket or a headset.
        usual=there[0][there[1]][0] if there and there[1] is not None else ""
        if usual and any(name.startswith(usual) for name in never):never.add(USUAL)
        if last==USUAL and (not is_there(there) or careful and usual!=mics["key"]):last=mics["real"]
        if last!=USUAL and (NO_MICROPHONE.search(usual) or HEADSET.search(usual) and not like(usual,better or real)):never.add(USUAL)
        return functools.partial(best,wanted=get_microphone(config) or USUAL,last=last,real=real,new=new,never=never if careful else (),careful=careful,better=better)
    def show_microphones(devices,place=None,new=()):
        """The list, and in it the one that is used. -> is it the choice of the user?"""
        names=[name for _,name,_ in devices]
        if place is None:place=next(iter(order(new)(devices)),-1)
        box.configure(values=names,state="readonly" if names else "disabled")
        if place<0:picked.set("")
        else:box.current(place)
        pop=f"{box}.popdown"
        if int(box.tk.call("winfo","exists",pop)) and int(box.tk.call("winfo","ismapped",pop)):
            # The open list would keep the old lines, and a click tells only the number of the line.
            if names:
                box.tk.call("ttk::combobox::ConfigureListbox",box)
                box.update_idletasks()
                box.tk.call("ttk::combobox::PlacePopdown",box,pop)
            else:box.tk.call("ttk::combobox::Unpost",box)
        return picked.get()==(get_microphone(config) or USUAL) or not get_microphone(config)
    def used(place,instead=False):
        """This one is open now. instead: the one before does not work"""
        devices,there=ready["val"][-1],mics["listed"] or ((),None)
        name=devices[place][1]
        plain=re.sub(r"^（\d+）","",name)
        if name==USUAL:key=there[0][there[1]][0] if there[1] is not None else ""
        else:key=max((short for short,_ in there[0] if plain.startswith(short)),key=len,default="")
        real=next((full for _,full,_ in devices if key and full.startswith(key)),key) if name==USUAL else name
        # Whoever has chosen the usual one of Windows still uses it, if this one is that.
        names=[one for _,one,_ in devices]
        if not get_microphone(config) and mics["last"]==USUAL in names and there[1] is not None and key==there[0][there[1]][0]:
            name=USUAL
            box.current(names.index(USUAL))
        # Another one than it should be only helps out, until that one or one like it is there.
        # When the one before is still there, somebody has made this one the usual one of Windows.
        before="" if mics["real"]==USUAL or not instead and name==USUAL==mics["last"] and any(full==mics["real"] for _,full,_ in devices) else mics["real"]
        should=mics["standin"] or before or (get_microphone(config) or "")
        mics.update(known={short for short,_ in there[0]},last=name,real=real,key=key,count=sum(short==key for short,_ in there[0]),
                    standin="" if not should or should==name or like(real,should) else should)
    def close_settings():
        panel.withdraw()
    full={}
    def spaces(part):
        for line in sheet.pack_slaves():
            told=ui.tk.splitlist(ui.tk.eval(f"pack info {line}"))
            gap=full.setdefault(line,[int(n) for n in told[told.index("-pady")+1].split()])
            line.pack_configure(pady=tuple(round(n*part) for n in (gap[0],gap[-1])))
        panel.update_idletasks()
    def toggle_settings():
        if panel.winfo_viewable():return close_settings()
        spaces(1)
        beside()
        show_way_back()
        panel.deiconify()
        panel.lift()
        panel.focus_set()
    def beside():
        """The settings stand beside the window."""
        left,top,right,bottom=area(review_hwnd)
        # Large letters on a low monitor: closer together, so that all of them are seen.
        # Two more lines come while a voice is being registered.
        for part in (.3,.1):
            if panel.winfo_reqheight()+px(40)+rim()[1]>bottom-top:spaces(part)
        width,height=settings_width,panel.winfo_reqheight()
        # Beside the place that the large window takes with the next sentence, too.
        far=ui.winfo_x()+ui.winfo_width()
        wide=max(ui.winfo_width(),view["size"][0] if view["size"] else large_width)
        # Where the large window was last counts only as long as nobody has moved the window.
        still=view["placed"] is not None and all(abs(a-b)<=2 for a,b in zip((ui.winfo_x(),ui.winfo_y()),view["placed"]))
        own=view["corner"][0] if view["corner"] and still else far-(ui.winfo_width()+wide)//2 if view["low"] and view["flat"] else far-wide
        own=max(left,min(own,right-wide-16))
        near,gap=ui.winfo_x(),px(12)
        # To the left of both, between them, or to the right of both
        x=next((x for x,fits in ((min(near,own)-width-gap,True),(far+gap,own-far>=width+16+2*gap),(near-width-gap,near-own-wide>=width+16+2*gap),(max(far,own+wide)+gap,True))
                if fits and left<=x<=right-width-16),None)
        # No room: rather over the place of the large window than over what is there now
        hides=lambda x,a,b:max(0,min(x+width,b)-max(x,a))
        y=min(ui.winfo_y(),lowest(bottom,height))
        if x is None:
            x=min((left,right-width-16),key=lambda x:(hides(x,near,far),hides(x,own,own+wide)))
            # Above the strip, if that is not enough
            if hides(x,near,far) and ui.winfo_y()+above-gap-height-rim()[1]>=top:y=ui.winfo_y()+above-gap-height-rim()[1]
        # Only the place: the height follows what stands there.
        panel.geometry(f"+{max(left,x)}+{max(top,y)}")
    look.title(panel)
    high=[0]
    def settle(event):
        """A line that comes while the window is open must not push the last one off the screen."""
        if event.widget is not panel or event.height==high[0]:return
        high[0]=event.height
        if not panel.winfo_viewable():return
        _,top,_,bottom=area(panel.winfo_id())
        low=max(top,lowest(bottom,event.height))
        if panel.winfo_y()>low:panel.geometry(f"+{panel.winfo_x()}+{low}")
    panel.bind("<Configure>",settle,add="+")
    panel.protocol("WM_DELETE_WINDOW",close_settings)
    panel.bind("<Escape>",lambda _:close_settings())
    def at_first():
        """The strip stands where it stood before anybody had moved it."""
        (x,y),first=view["home"],first_place()[0]
        return view["low"] and x==first and area(at=(x-strip_width//2,y))==area()
    def show_way_back():
        """The way back can be taken when the strip or the large window stands elsewhere. Win + an arrow moves that without a hand on its title."""
        there=(ui.winfo_x(),ui.winfo_y(),ui.winfo_width(),ui.winfo_height())
        moved=bool(review_slot.winfo_manager()) and ui.state()=="normal" and bool(view["placed"]) and any(abs(a-b)>2 for a,b in zip(there,(*view["placed"],*view["given"])))
        back_button.state(["disabled" if at_first() and not view["corner"] and not moved else "!disabled"])
    def put_back():
        """The strip stands where it first was, and the window with the text opens above it again."""
        view.update(home=first_place(),low=True,corner=None,alone=False,down=False,back=True,changed=time.monotonic())
        keep_place()
        arrange()
        make_room()
    def make_room():
        """The settings do not stand over the window that has just come there."""
        upper=ui.winfo_y()+(above if view["flat"] else 0)
        if panel.winfo_viewable() and ui.state()!="zoomed" and (panel.winfo_x()<ui.winfo_x()+ui.winfo_width() and ui.winfo_x()<panel.winfo_x()+panel.winfo_width()
            and panel.winfo_y()<ui.winfo_y()+above+ui.winfo_height() and upper<panel.winfo_y()+above+panel.winfo_height()):beside()
    def middled(edge,y):
        """Let go on the taskbar near the middle of its monitor, the strip stands in the middle."""
        a,b=windows.sides((edge-strip_width//2,y))
        middle=(a+b+strip_width)//2-px(8)
        return middle if abs(edge-middle)<=px(16) else edge
    def go_home(here):
        """The large window becomes the strip again. That stands in the middle of its monitor then, wherever it has been moved.
        here: the free part of that monitor"""
        if here==area():home=first_place()
        else:
            a,b=windows.sides((here[0]+1,here[3]-1))
            home=(a+b+strip_width)//2-px(8),here[3]-1
        if view["low"] and view["home"][0]==home[0]:return
        # The large window opens above it again, unless the user has put that somewhere by itself.
        view.update(home=home,low=True,corner=view["corner"] if view["alone"] else None)
        keep_place()
    def keep_place():
        """The next start finds the strip where the user has put it."""
        # In the middle it stays there on another screen as well.
        place=None if at_first() else (*view["home"],view["low"])
        if place==get_place(config):return
        try:save_setting(config,"place",place)
        except OSError:pass
    def arrange():
        """Give the window the size for what it shows, and its place. Called often; it acts on a change only."""
        if ui.state()=="iconic":return
        # Windows puts back the size a window had when its title was taken, the last time a moment after it was let go.
        if windows.title_held():view.update(held=time.monotonic(),let_go=True,back=view["back"] and ui.state()=="zoomed",hand=((ui.winfo_x(),ui.winfo_y()),(ui.winfo_width(),ui.winfo_height())))
        if time.monotonic()-view["held"]<0.1:return
        if panel.winfo_viewable():show_way_back()
        opened=bool(review_slot.winfo_manager())
        asking=bool(states.get("first") or states.get("short") or states.get("short_done")) and not opened
        if asking!=bool(question.winfo_manager()):
            if asking:question.pack(fill="x",after=bar,padx=1,pady=(0,1))
            else:question.pack_forget()
        asked=str(question_text.cget("text")) if asking else ""
        def ground():
            """The free part of the monitor where the window belongs. The strip on the taskbar keeps its monitor, wherever the large window is."""
            if not view["low"]:return area(review_hwnd)
            (x,y),wide=(view["corner"],large_width) if opened and view["corner"] else (view["home"],-strip_width)
            return area(at=(x+wide//2,y))
        def shows():
            # On the taskbar it goes along when that moves, or when the monitor gets another size.
            return opened,0 if opened else bar.winfo_reqheight(),asked,ground() if view["low"] else None
        # A maximized window has no position of its own. Windows fits it to another monitor or taskbar.
        zoomed=ui.state()=="zoomed"
        if zoomed and opened and view["key"] and shows()[:3]==view["key"][:3]:return
        # The keys of Windows make half of the monitor of the strip, or all of it. It stays the strip, where it was.
        bent=not opened and bool(view["key"]) and not view["key"][0] and (zoomed or any(abs(a-b)>2 for a,b in zip((ui.winfo_width(),ui.winfo_height()),view["given"])))
        let_go,view["let_go"]=view["let_go"] and not (zoomed and opened) and not view["back"],False
        # The keys of Windows can bring it to another monitor as well. That is as good as by hand.
        if view["low"] and view["key"] and not let_go and not bent and not zoomed and (ui.winfo_x(),ui.winfo_y())!=view["placed"] and ui.winfo_y()>-30000:
            let_go=(ui.winfo_width(),ui.winfo_height())==view["given"] and view["key"][3]==ground()!=area(review_hwnd)
            if let_go:view["hand"]=((ui.winfo_x(),ui.winfo_y()),view["given"])
        if shows()==view["key"] and not let_go and not bent and not view["back"]:return
        back,view["back"]=view["back"],False
        if zoomed:ui.state("normal")
        # A position given a moment ago is read back only after this.
        ui.update_idletasks()
        mapped,at,size=bool(ui.winfo_ismapped()),(ui.winfo_x(),ui.winfo_y()),(ui.winfo_width(),ui.winfo_height())
        beside,around=rim()
        *_,bottom=area(review_hwnd)
        again=bent and not let_go or back
        if again:at,size=view["placed"],view["given"]
        if mapped and view["placed"]:
            large=view["key"][0]
            # At an edge of the monitor Windows makes half or a quarter of the monitor of it. The strip stays as it was in the hand.
            if let_go and not large and (zoomed or size!=view["given"]):(at,size),again=view["hand"],True
            starts=[a-b for a,b in zip(at,view["placed"])]
            grown_by=[a-b for a,b in zip(size,view["given"])]
            # Pulled at an edge, the window keeps the opposite one. Moved, it keeps neither.
            moved=any(abs(a)>2 and abs(a+b)>2 for a,b in zip(starts,grown_by))
            edge=at[1]+size[1]+around
            if moved and large and view["low"]:
                # The large window goes alone, and opens again where the user has put it. Only the strip can be taken from the taskbar.
                if let_go:
                    down=edge>bottom-px(40)
                    # What Windows has made of it at an edge of the monitor stands there already.
                    again=down and edge!=bottom+seen[2]
                    view.update(corner=at,down=down,alone=True)
            elif moved and (let_go or not view["low"]):
                # Let go near the taskbar or below its edge, it stands on it. The large window reaches down there anyway: it has to be pulled down.
                put=let_go and (starts[1]>px(20) and edge>bottom-px(8) if large else edge>bottom-px(40))
                # The strip moved along the taskbar: a large window that the user has put somewhere is still there.
                alone=view["alone"] and view["low"] and put and not large
                end=at[0]+((size[0]+strip_width)//2 if put and large else size[0])
                # The strip goes back to the middle: then the large window alone stands where the user has just put it.
                own=large and states["returns"]
                view.update(home=(middled(end,at[1]) if put else end,at[1]),corner=at if own else view["corner"] if alone else None,alone=alone or own,down=put if own else view["down"],low=put)
                again=again or put
            # What the user made of the large window is used again.
            if large and any(abs(b)>2 for b in grown_by):view.update(size=size,corner=at,down=view["low"] and edge>bottom-px(8))
            if let_go:
                view.update(placed=at,given=size)
                if moved:keep_place()
        if view["key"] and view["key"][0] and not opened:
            view["room"]=True
            if states["returns"]:go_home(ground())
        key=shows()
        if key==view["key"] and not again:return
        # Another button may stand under the mouse now.
        if view["key"] and key[::2]!=view["key"][::2]:view["changed"]=time.monotonic()
        if not opened:hide_mic_hint()
        if opened==view["flat"]:
            shape(not opened)
            # The words of the other one do not fit. This comes back here with its own.
            return show_words()
        left,top,right,bottom=ground()
        own=view["size"] if opened else None
        width=min(own[0] if own else large_width if opened else strip_width,right-left-30)
        wrap(width)
        ui.update_idletasks()
        if opened:height=own[1] if own else max(px(LARGE_HEIGHT-32),ui.winfo_reqheight())
        else:height=ui.winfo_reqheight()
        # A monitor shorter than the default keeps all controls reachable by reducing the editor area.
        height=min(height,max(380,bottom-top-around-5))
        ui.minsize(min(px(560) if opened else px(360),width),min(px(440),height) if opened else height)
        # A size that does not fit there is put as near as possible. The next one that fits goes back.
        # From the taskbar the large window grows to both sides.
        x,y=opened and view["corner"] or (view["home"][0]-((strip_width+width)//2 if view["low"] else width),view["home"][1])
        if view["down"] if opened and view["corner"] else view["low"]:y=bottom
        # On the taskbar what is seen of it stands at the edge: the frame that nobody sees goes beyond.
        over,past,under=seen if view["low"] else (0,0,0)
        # Of the strip nothing is seen but the row itself.
        if not opened:over=past=under=side
        x,y=max(left-over,min(x,right-width-beside+past)),max(top-(0 if opened else above),min(y,bottom-height-around+under))
        def clear(x):
            """The settings stand open where it would come: it goes beside them. None: there is no room"""
            a,b=panel.winfo_x()-px(12),panel.winfo_x()+panel.winfo_width()+2*side+px(12)
            if x>=b or x+width+2*side<=a or y>=panel.winfo_y()+panel.winfo_height()+above or y+height+around<=panel.winfo_y():return x
            return next((new for new in (b,a-width-2*side) if left-over<=new<=right-width-beside+past),None)
        if opened and panel.winfo_viewable() and not back:
            # Where the user has put it, and where there is no room, they go.
            there=None if view["corner"] else clear(x)
            if there is None:view["room"]=True
            else:x=there
        view["placed"]=(x,y)
        view.update(large=opened,given=(width,height),key=shows())
        if opened:cut(0,0)
        ui.geometry(f"{width}x{height}+{x}+{y}")
        # Windows tells Tk the place once more when a window is cut. Until the new one is given that is the old one.
        ui.update_idletasks()
        if not opened:
            cut(width,height)
            if view["held_low"]!=view["low"]:hold()
        if view["room"]:
            view["room"]=False
            make_room()
            if opened and not view["corner"]:
                # They have gone as far as they can. Now there may be room beside them.
                ui.update_idletasks()
                there=clear(x)
                if there not in (None,x):
                    view["placed"]=(there,y)
                    ui.geometry(f"+{there}+{y}")
                    ui.update_idletasks()
    def keyboard(widget):
        """Give a widget of this window the keyboard, but never take it from another window of this program."""
        at=str(ui.tk.call("focus"))
        elsewhere=bool(at) and str(ui.tk.call("winfo","toplevel",at))!="."
        # Tk keeps the wish for a body that is not on the screen yet and would grant it later.
        if elsewhere and widget is not ui:return
        widget.focus_set()
        if elsewhere:ui.tk.call("focus",at)
    def reaching():
        """The mouse is moving over the window, on its way to a button."""
        return time.monotonic()-view["moved"]<1 and ui.winfo_containing(*view["at"]) is not None
    def routine(text):
        """What the body and the button say as well. In the large window it gives way to everything else."""
        return not text or text==states.get("done") or text.startswith(ROUTINE)
    def message():
        """The large window: what the user should know now. The newest comes first, and no other one is lost behind it."""
        state=states["preview"]["state_line"].get()
        if states.get("open") and routine(state):state=states["open"]
        told=[text for text in ((status.get(),state) if view["voice"]=="status" else (state,status.get())) if not routine(text)]
        # The microphone itself shows that it is off.
        if len(told)>1 and MIC_OFF in told:told.remove(MIC_OFF)
        if len(told)>1 and (told[1] in told[0] or told[0] in told[1]):told=[max(told,key=len)]
        # What the user has to do something about stands first.
        if told:return "\n".join(sorted(told,key=lambda text:not text.startswith((*ALARMS,states.get("amber") or NOT_YET))))
        return "入れたい欄をクリックしてください。" if not place_name() else hint() if states["phase"]=="listen" else ""
    def hint():return ok_hint(key_name(keys.has["enter"]) if "enter" in keys.has else "")
    def place_name():
        """Where a text would go now. Empty: nowhere yet"""
        spot=states["blind"] or states["spot"]
        return spot.label if spot is not None else ""
    def footnote(large):
        """Where the words go, or that they still wait. In the large window the button says that."""
        panel=states.get("preview")
        if large or states["phase"] not in ("ready","listen","draining","review"):return ""
        if panel is not None and panel["has_body"]():
            if shown.get().startswith(NOT_YET):return ""
            return NOT_YET[:-1] if states.get("open",NOT_YET).startswith(NOT_YET) and not states.get("pasted") else "確かめてください"
        if not states["enabled"] or states.get("mic_bad"):return ""
        there=place_name()
        # What has just been told is not said twice.
        if not there or shown.get().startswith(there+" に"):return "" if there or states["phase"]!="listen" else "入れる欄は、あとで選べます"
        # Without the OK only into the field that has the cursor.
        at_once=states["direct"] and states["blind"] is None and states["here"]==states["spot"]
        return there+(" にそのまま入れます" if at_once else " に入れます")
    def shortened(text,room):
        """Of the line that tells where the words go only the name is cut. Nothing is measured twice in a row."""
        if fitted.get("beside",("",0,""))[:2]!=(text,room):
            name,to,end=text.partition(" に")
            fitted["beside"]=text,room,look.cut(name,12,room-look.measure(to+end,12))+to+end if to else look.cut(text,12,room)
        return fitted["beside"][2]
    fitted={}
    def fitting(text,room,size):
        """The end is cut, so that it is not wider than room. Nothing is measured twice in a row."""
        if fitted.get(size,("",0,""))[:2]!=(text,room):
            fitted[size]=text,room,look.cut(text,size,room)
        return fitted[size][2]
    def last_rows(said):
        """The last two rows of what is being said. They are made from its beginning: only new letters come, and nothing moves in a row that is being read."""
        text,room="\u00a0".join(said.split()),line["room"]
        if view["full"]==(text,room):return view["two"]
        rows,at,same=view["rows"],0,0
        if view["full"] and view["full"][1]==room:
            while same<len(rows)-1 and text.startswith(rows[same]+rows[same+1][:1],at):
                at+=len(rows[same])
                same+=1
        rows=rows[:same]+look.fold(text[at:],13 if view["flat"] else 15,room,False).split("\n")
        view.update(full=(text,room),rows=rows,two="\n".join(rows[-2:]))
        return view["two"]
    def last_row(said):
        """The end of a text that waits. It does not grow, so its beginning may be cut."""
        room=line["room"]
        if line["tail"][:2]!=(said,room):
            text=there="\u00a0".join(said[-400:].split())[-80:]
            while look.measure(there,13)>room:text=text[1:];there="…"+text
            line["tail"]=said,room,there
        return line["tail"][2]
    def show_words(again=False):
        """What is being said, or the end of the text that waits for the OK. Else a message, and in the large window only what is new in it."""
        at=ui.winfo_pointerxy()
        if at!=view["at"]:view.update(at=at,moved=time.monotonic())
        if view["pressed"] and max(abs(a-b) for a,b in zip(at,view["pressed"][:2]))>px(8):view["pressed"]=None
        panel=states.get("preview")
        large=bool(review_slot.winfo_manager())
        words=""
        if panel is not None and states["phase"] in ("listen","draining","review"):
            # A text that waits has one row in the strip: below it stands that it waits.
            words=last_rows(panel["drafted"]()) if large else (last_rows if panel["drafted"]() or not view["flat"] else last_row)(panel["words"]())
            # Beside the buttons there is no room for a second one and for where the words go. That is worth more than the row before.
            if view["flat"] and not large and commands.winfo_manager():words=words[words.rfind("\n")+1:]
        wanted=panel is not None and states["phase"] in ("listen","draining","review") and (large or bool(words) or panel["has_body"]())
        if view["news"]:
            # A message that comes while the words are shown takes their place for a moment.
            view["news"]=False
            warned=states.pop("warned",0.0)
            view["until"]=time.monotonic()+6 if words and not status.get().startswith(("聞き取り中",BOX_FIRST)) else warned
        if time.monotonic()<view["until"] and states["phase"]!="draining":words=""
        text=words or (message() if large and panel is not None else status.get())
        if text.startswith(HEARD):text=words=last_rows(text[len(HEARD):])          # they go in without an OK
        spot=states["blind"] or states["spot"]
        # It does not begin to listen by itself there.
        if text==READY and states["phase"]=="ready" and (not states["by_itself"] or spot is not None and not spot.chat):text=TALK
        if (text,bool(words))!=(line["text"],line["words"]):
            line.update(text=text,words=bool(words))
            shown.set(text.replace("\n","") if words else text)
            # Words stay as they are. Of a message the first sentence tells what is, the rest what to do.
            # A line that ends early at a space looks broken: there are no spaces between Japanese words.
            head,_,more=(text,"","") if words else text.replace(" ","\u00a0").partition("。")
            line.update(head=head,after=more.lstrip("\n"),more=None)
            alarm=not words and text.startswith((*ALARMS,states.get("amber") or NOT_YET))
            # The line that stands there all day is not as bright as the text of the user.
            line["ink"]="bad" if alarm else "sub" if text==hint() else "ink"
            status_label.configure(foreground=look.c[line["ink"]])
        # In the strip one takes the place of the other. Not while the user is about to press it.
        over=ui.winfo_containing(*at) if view["flat"] else None
        meant=view["flat"] and any(w.winfo_ismapped() and (w is over or w.instate(["pressed"]) or str(w)==str(ui.tk.call("focus"))) for w in pages)
        if wanted and not meant and view["flat"] and not sizer.winfo_manager() or not wanted and view["flat"] and sizer.winfo_manager():view["swapped"]=time.monotonic()
        if wanted and meant and not sizer.winfo_manager():pass
        elif wanted:
            text="小さくする" if large else "本文を開く"
            if str(sizer.cget("text"))!=text:sizer.configure(text=text)
            if not sizer.winfo_manager():sizer.pack(side="right")
        elif sizer.winfo_manager():sizer.pack_forget()
        if view["flat"]:
            # The row has no room for all of them. The large window has these two as well.
            for word in pages:
                if wanted and sizer.winfo_manager() and word.winfo_manager():word.pack_forget()
                elif not wanted and not word.winfo_manager():word.pack(side="right")
        # Who speaks reads the words. The other ones come back with the mouse, until that rests: it often lies where the microphone was turned on.
        quiet=bool(words) and not large and (panel is None or bool(panel["drafted"]())) and not states.get("open") and (ui.winfo_containing(*at) is None or view["flat"] and time.monotonic()-view["moved"]>=1.5)
        quiet=quiet and str(ui.tk.call("focus")) in ("",".")          # who comes with the keyboard needs them as well
        if quiet and commands.winfo_manager():commands.grid_remove()
        elif not quiet and not commands.winfo_manager():commands.grid()
        flat=view["flat"]
        room=line["room"] if flat and not quiet else line["width"]-px(SMALL_MARGIN) if flat else line["room"]-(0 if quiet else commands.winfo_reqwidth())
        text,more=footnote(large),line["after"]
        # The strip has two rows. What has to be done comes before where the words go.
        if flat and more and text.endswith("入れます"):
            # But what has gone in there is no news when the next words go somewhere else.
            if routine(line["text"]) and place_name() not in line["head"]:more=""
            else:text=""
        # Beside two rows of words there is not as much room as below one.
        line["beside"]=shortened(text,px(170)) if flat and quiet else ""
        text=line["beside"] if line["beside"] and "\n" in first.get() else fitting(text,room,12 if flat else 13)
        # One small line has its place beside the words that can be pressed.
        if more and not text:
            if line["fits"] is None or line["fits"][:2]!=(more,room):line["fits"]=more,room,"\n" not in more and look.measure(more[:-1],12 if flat else 13)<=room-(0 if flat else px(16))
            if line["fits"][2]:text,more=more[:-1],""
        if foot.get()!=text:foot.set(text)
        if more!=line["more"]:
            line["more"]=more
            lay()
        if panel is not None:panel["name"](place_name())
        if flat:
            stand()
            # Another row for the words: they are set once more before anybody sees them.
            if wrap() and not again:return show_words(True)
        arrange()
    def sizer_click():
        panel=states.get("preview")
        if panel is None:return
        if not review_slot.winfo_manager():
            panel["show"]()
            view["works"]=True
            return
        panel["hide"]()
        view["manual"]=True
        # The user wants to look at the other window again.
        back=states["trail"][-1][1] if states["trail"] else None
        if windows.mine(windows.front()) and windows.alive(back):windows.bring(back)
    silence=ttk.Combobox(setting("話し終えてから待つ時間"),width=5,state="readonly",justify="right",values=[f"{x:g}秒" for x in PAUSES],textvariable=pause_ui,font=look.font(13))
    silence.grid(row=0,column=1,sticky="e")
    def save_pause(_):
        if states.get("rolling") is not None:
            with states["audio_lock"]:states["rolling"].wait(pause())
        try:
            save_setting(config,"pause_seconds",pause())
            status.set("話し終えてから待つ時間を、"+pause_ui.get()+"にしました。")
        except (OSError,ValueError):
            status.set("設定を保存できませんでした。少し待って、もう一度選んでください。")
    silence.bind("<<ComboboxSelected>>",save_pause)
    glossary=Glossary(data/"terms.tsv")
    SIGNALS.set(get_signals(config))
    keys_now,keys_chosen=get_keys(config)
    unread=bool(settings(config).get("unread"))
    if unread:news.append(UNREAD)
    keys=Keys(windows.api,keys_now,lambda event:control.put(event),windows.front)
    signals=None            # the window for both
    def show_signals():
        if keys.resting:return      # another one is being chosen
        key=keys.has.get("enter")
        line=f"「{SIGNALS.phrases[0]}」か {key_name(key)} で入ります。"
        # One row, also with long words and a long key: the window with the settings keeps its height.
        signal_line.set(line if key and look.measure(line,13)<=px(320) else f"「{shorter(SIGNALS.phrases[0],12)}」と言うと入ります。")
    def save_signals(what,value):
        show_signals()
        if what=="signals":render_focus()           # the words that are read for a registration
        if unread:return False          # What the file holds is not known, and would be written over.
        try:save_setting(config,what,value)
        except OSError:return False
        return True
    def open_signals():
        """The words and the keys that enter a text. There is one such window."""
        nonlocal signals
        if signals is not None and signals.top.winfo_exists():
            signals.top.deiconify()
            signals.top.lift()
            signals.entry.focus_set()
            return
        top=tk.Toplevel(ui)
        top.transient(ui)
        signals=SignalsWindow(top,tk,ttk,look,area(review_hwnd),keys,save_signals,hear_signal,drop_signal)
        signals.missing=[action for action,key in keys.now.items() if key is not None and action not in keys.has]
        signals.show_keys()
    def asks_words():
        """How far the recording of a signal is: wait, say, write. None: there is none"""
        if states["phase"] in ("enrolling","embedding"):return None if states.get("what")!="words" else "say" if states["phase"]=="enrolling" else "write"
        return "wait" if "words" in (states.get("focus_after_drain"),states.get("asked")) else None
    def hear_signal(again=False):
        """The button of that window, or what has waited since then. If nothing is recorded, the window tells why."""
        before=None if again else asks_words()
        enrollment_click(again,"words")
        if not before and not asks_words() and signals is not None and signals.top.winfo_exists():signals.note.say(status.get(),BAD)
    def drop_signal():
        if asks_words():enrollment_click(what="words")
    def goes_on():
        """The words have interrupted the listening. It begins again when the user is back in the field, not over the window of the signals. words_on: the window with that field"""
        return bool(states.get("words_on")) and states["phase"]=="review" and not states.get("fault") and "handoff" not in states
    def words_heard(text):
        """text: None: the recording has failed."""
        if text is None:trouble(CUT_OFF)
        else:status.set((RESUMES if goes_on() else STOPPED+GO_ON if states["phase"]=="review" else READY) if states["enabled"] else MIC_OFF)
        if signals is not None and signals.top.winfo_exists():signals.heard(text)
    def keys_there(missing,asked):
        """Windows has given the keys. missing: another program has these"""
        if asked is not keys.now:return     # the answer to other ones, which the window has not read in time. The next one follows.
        windows.shortcuts=tuple(code for _,code in keys.has.values())
        show_signals()
        if signals is not None and signals.top.winfo_exists():signals.keys_there(missing)
        # At the start. The one for 入れる is new to the user as long as it is the one that came with the program.
        names=[key_name(keys.now[action]) for action in missing if action!="enter" or action in keys_chosen]
        if names and not states.get("keys_told"):news.append(keys_taken(names))
        states["keys_told"]=True
    dictionary=None
    def dictionary_changed():
        last_result.words(glossary.rules(),glossary.trouble)
        if states.get("short"):ask_about_names()
    def short_answer():
        """What the user has said about the names among the short phrases. closed: nothing, the question was closed. None: not asked yet"""
        return states.get("short_answer") or settings(config).get("short_phrases_asked")
    def short_over(answer,done=None):
        """The question goes away and does not come again. done: (the change, what to say) is shown in its place for a while"""
        states.pop("short",None)
        states["short_answer"]=answer
        if done is not None:
            change,text=done
            states["short_done"]=dict(change=change,until=None)
            ask(text,"",*([("元に戻す",short_undo)] if change else []))
            if review_slot.winfo_manager():status.set(text)         # the question has no place above the body
        arrange()
        try:save_setting(config,"short_phrases_asked",answer)
        except OSError:pass
    def short_decided(done=None):short_over(True,done)
    def short_closed():
        """The window of the dictionary was closed without an answer. That is one as well: not now."""
        if not states.get("short"):return
        short_over("closed")
        status.set("今のままにしました。「辞書」を開くと、いつでも選べます。")
    def keep_short():
        short_decided()
        if dictionary is not None and dictionary.top.winfo_exists():dictionary.settled()
        status.set(DictionaryWindow.KEPT)
    def short_all():
        """All the names that the question shows become words, with one press."""
        chosen=states.get("short_names") or []
        try:
            before=glossary.lines()
            if not {e.written for e in short_names(entries(before)[0])}&set(chosen):          # deleted elsewhere
                short_decided((None,DictionaryWindow.GONE))
                return
            change=glossary.save(lambda lines:to_words(lines,chosen))
        except (Refused,Changed) as exc:
            status.set(str(exc) or "辞書が変わりました。もう一度押してください。")
            return
        old,new=change or (before,before)
        text=became(chosen,[e.written for e in entries(old)[0]],{(e.written,e.alone) for e in entries(new)[0]})[1]
        short_decided((change,text))
        dictionary_changed()
        if dictionary is not None and dictionary.top.winfo_exists():dictionary.settled(text)
    def short_undo():
        try:glossary.undo(states["short_done"]["change"])
        except Refused as exc:
            status.set(str(exc))
            return
        except Changed:status.set("その後の変更と重なるため、元に戻せませんでした。「辞書」で直してください。")
        else:status.set("元に戻しました。「辞書」から、いつでも変えられます。")
        states.pop("short_done",None)
        arrange()
        dictionary_changed()
    def open_dictionary(names=False):
        """The window of the dictionary. There is one: it comes to the front when it is open already. names: ask about them there, and show nothing else"""
        nonlocal dictionary
        if dictionary is not None and dictionary.top.winfo_exists():
            field=dictionary.top.focus_lastfor()        # deiconify takes the keyboard out of it
            dictionary.top.deiconify()
            dictionary.top.lift()
            (dictionary.form.a if field in (None,dictionary.top) else field).focus_set()
        else:
            top=tk.Toplevel(ui)
            top.transient(ui)
            dictionary=DictionaryWindow(top,glossary,tk,ttk,look,area(review_hwnd),dictionary_changed,short_decided,short_closed)
            if short_answer()=="closed" or states.get("short"):dictionary.remind()
        if names:dictionary.choose()
    question=ttk.Frame(ui,name="question",padding=(px(SMALL_MARGIN-6-look.WORD),px(6),px(8),px(6)))
    question.columnconfigure(0,weight=1)
    question_text=ttk.Label(question,style="Line.TLabel")
    question_text.grid(row=0,column=0,sticky="w",padx=(px(look.WORD),0))
    question_more=ttk.Label(question,style="Under.TLabel")
    question_more.grid(row=1,column=0,sticky="w",padx=(px(look.WORD),0),pady=(px(2),0))
    answers=ttk.Frame(question)
    def ask(text,more,*buttons):
        """buttons: (title, what it does). The first one goes on and stands at the right, the second one beside it, one more at the left.
        Without more it tells what was done: one line, with the way back at its end."""
        question_text.configure(text=look.fold(text,13,px(SMALL_WIDTH-70 if more else SMALL_WIDTH-150)),style="Line.TLabel" if more else "Sub.TLabel")
        question_more.configure(text=look.fold(more,12,px(SMALL_WIDTH-70)))
        question_more.grid() if more else question_more.grid_remove()
        for old in answers.winfo_children():old.destroy()
        for i,(title,action) in enumerate(buttons):
            style="Main.TButton" if more and not i else "TButton"
            answer=ttk.Button(answers,text=title,command=action,style=style)
            answer.bind("<ButtonPress-1>",unmeant)
            answer.pack(side="left" if i>1 else "right",padx=(0,0 if i else look.ends(style)))
        answers.grid(row=2 if more else 0,column=0 if more else 1,sticky="ew",pady=(px(4) if more else 0,0))
    def ask_about_names():
        """A name that was registered for being said alone never works in a sentence. That is asked once."""
        if short_answer() or states.get("first"):return
        try:names=[e.written for e in short_names(entries(glossary.lines())[0])]
        except Refused:return
        if names and names!=states.get("short_names"):
            states["short_names"]=names
            several=len(names)>1
            ask(f"登録した{len(names)}件を、文の中でも使いますか？" if several else f"「{shorter(names[0],8)}」を、文の中でも使いますか？",
                (named(names)+"\n" if several else "")+"今は、文の中では使っていません。",
                (f"{len(names)}件とも使う" if several else "使う",short_all),("今のまま",keep_short),*([("選ぶ",lambda:open_dictionary(True))] if several else []))
        states["short"]=bool(names)
        arrange()
    def ask_first():
        """The first start: nothing opens the microphone before the user has said when it may."""
        states["first"]=True
        ask("チャットの欄で、自動で聞き始めますか？",
            "ChatGPT や Claude などの入力欄にカーソルを置くと、マイクが入ります。ほかの画面に移っても、声が続く間は聞き取ります。声は、このパソコンの中だけで文字にします。",
            ("自動で始める",lambda:first_answered(True)),("ボタンを押した時だけ",lambda:first_answered(False)))
        arrange()
    def first_answered(on):
        states.pop("first",None)
        by_itself_ui.set(on)
        by_itself_changed()
        arrange()
        if ready:ask_about_names()
    ready={}; results=queue.Queue()
    # here: the field with the text cursor now, None while this program or no field is in front.
    # spot: the last such field outside of it. explicit: the user started the microphone.
    # by_itself: listening starts by itself in the field of a chat. idle: the field where listening ended by itself. said: phrases on their way without an OK.
    states={"phase":"loading","job":0,"enabled":True,"explicit":False,"here":None,"spot":None,"blind":None,"idle":None,
            "said":[],"trail":deque(maxlen=60),"goals":deque(maxlen=60),"auto_due":0.0,"look_due":0.0,"direct":get_direct(config),"returns":get_returns(config),"by_itself":get_by_itself(config) is True,"rescue_due":0.0,"focus_on":False}
    # ---- one's own voice first. focus_profile: the voice, until the program ends. focus_on: it is used.
    # Something is still being recorded when a button is pressed: focus_after_drain registers the voice after that, focus_toggle_after_drain switches after it.
    focus_there=voice_available(ROOT/"engine",voice_path())
    FOCUS_NOTE="まわりの人の声や動画の音を、拾いにくくします。"
    focus_line=tk.StringVar(value=FOCUS_NOTE)
    focus_ui=tk.BooleanVar(value=False)
    enroll_label=tk.StringVar(value="自分の声を登録")
    focus_assets=None

    def render_focus():
        going=states["phase"] in ("enrolling","embedding") and states.get("what")!="words"
        known=states.get("focus_profile") is not None
        focus_line.set(f"約{ENROLL_SECONDS:g}秒のうちに、ご自身だけで読んでください。\n「{to_read()}」" if going and states["phase"]=="enrolling" else "声を登録しています。" if going else
                       "登録した声は、打聞を閉じるまで使えます。" if known else FOCUS_NOTE)
        focus_ui.set(known and states["focus_on"])
        enroll_label.set("登録を中止" if going else "声を登録し直す" if known else "自分の声を登録")
        if focus_there:
            quiet=states["phase"] in ("ready","review")
            focus_btn.configure(state="normal" if ready and (quiet or states["phase"] in ("listen","draining")) else "disabled")
            forget_btn.configure(state="normal" if quiet else "disabled")
            if known!=bool(forget_btn.winfo_manager()):forget_btn.pack(side="left") if known else forget_btn.pack_forget()

    def stop_enrollment():
        capture=states.pop("enrollment",None)
        if capture is None:return
        stream=capture["stream"]
        try:stream.abort()
        except Exception:pass
        finally:
            try:stream.close()
            except Exception:pass

    def enrolled():
        """The registration is over, one way or the other."""
        states.pop("focus_token",None)
        states["phase"]=states.pop("focus_return_phase","ready")
        # A sentence that found no field may have become a body in the meantime.
        panel=states.get("preview")
        if states["phase"]=="ready" and panel is not None and panel["has_body"]():states["phase"]="review"

    def cancel_enrollment():
        stop_enrollment()
        enrolled()
        states.pop("focus_after_drain",None)
        status.set("録音をやめました。"+(RESUMES if goes_on() else "") if states.get("what")=="words" else "声の登録を取り消しました。")
        render_focus()

    def enrollment_click(again=False,what="voice"):
        """what: the voice is registered, or the words of a signal are said once"""
        other,waits={"voice":"words","words":"voice"}[what],(states.get("focus_after_drain"),states.get("asked"))
        if not again and (states.get("what")==other if states["phase"] in ("enrolling","embedding") else other in waits):
            status.set("今の録音が終わってから、もう一度押してください。")
            return
        if states["phase"] in ("enrolling","embedding"):
            cancel_enrollment()
            return
        if not again and what=="words" and what in waits:
            for key in ("focus_after_drain","asked"):
                if states.get(key)==what:states.pop(key)
            status.set("録音をやめました。")
            return
        if not ready:
            # What the user can do about an error stays there.
            if states["phase"]!="error":status.set("準備しています。少し待って、もう一度押してください。" if what=="words" else "自分の声を優先する機能を準備しています。")
            return
        if states["phase"] in ("listen","draining"):
            states["focus_after_drain"]=what
            if what=="words" and states["phase"]=="listen":states["words_on"]=getattr(states["blind"] or states["spot"],"top",0) or True
            if states["phase"]=="listen":finish()
            status.set("いまの音声を本文に残してから、録音を始めます。" if what=="words" else "いまの音声を本文に残してから、声の登録を始めます。")
            return
        if states["phase"] not in ("ready","review") or states.get("busy") or states.get("looking"):
            status.set("今の処理が終わってから、もう一度押してください。")
            return
        if not again and moved():
            look_for_microphones(what)
            return
        idx=box.current()
        if idx<0:
            given_up()
            status.set(MIC_DENIED if microphone_denied() else NO_DEVICE)
            return
        _,sd,_,devices=ready["val"]
        dev_id,_,rate=devices[idx]
        stream=None
        try:
            bank=Enrollment(rate)
            seconds=WORDS_SECONDS if what=="words" else ENROLL_SECONDS
            bank.size=round(rate*seconds)
            def record(frames,count,_time,flags):
                bank.feed(frames,count,flags)
                if count and count==len(frames):states["level"][0]=max(states["level"][0],float((frames*frames).mean())**0.5)
            stream=sd.InputStream(device=dev_id,samplerate=rate,channels=1,dtype="float32",blocksize=max(1,rate//20),callback=record)
            stream.start()
        except Exception as exc:
            if stream is not None:
                try:stream.close()
                except Exception:pass
            given_up()
            text,number=mic_trouble(exc,states.get("mic_again",False))
            last_result.microphone(number)
            status.set(text)
            return
        for key in ("mic_bad","mic_again"):states.pop(key,None)
        last_result.hears()
        states.update(focus_token=object(),focus_return_phase=states["phase"],phase="enrolling",what=what,
                      enrollment=dict(bank=bank,stream=stream,deadline=time.monotonic()+seconds+2.0))
        status.set("合図の言葉だけを言ってください。" if what=="words" else "録音中です。設定に出ている言葉を、ご自身だけで読んでください。")
        render_focus()

    def enrollment_recorded(now):
        """Its 5 seconds are over, or no sound comes."""
        capture=states["enrollment"]
        bank=capture["bank"]
        if not bank.ready() and now<capture["deadline"]:return
        stop_enrollment()
        try:blocks=bank.take()
        except ValueError as exc:
            enrolled()
            if states.get("what")=="words":words_heard(None)
            else:trouble("声を登録できませんでした。"+str(exc))
        else:
            states["phase"]="embedding"
            words=states.get("what")=="words"
            status.set("聞いた言葉を文字にしています…" if words else "声を登録しています…")
            work.put((hear_words if words else build_profile,(states["focus_token"],blocks,bank.rate)))

    def hear_words(token,blocks,rate):
        """What the recogniser writes for the words that shall be a signal"""
        try:text=str(recognize(ready["val"][2],blocks,rate))
        except Exception as exc:
            text=""
            note_error(data,VERSION,exc)
        results.put(("words",(token,text),None))

    def build_profile(token,blocks,rate):
        nonlocal focus_assets
        try:
            if focus_assets is None:focus_assets=load_voice(ROOT/"engine",voice_path())
            results.put(("focus_profile",(token,make_profile(focus_assets,blocks,rate)),None))
        except Exception as exc:
            if not isinstance(exc,ValueError):note_error(data,VERSION,exc)
            results.put(("focus_error",(token,str(exc) if isinstance(exc,ValueError) else why_not_ready(exc)),None))

    def set_focus():
        """The switch. The first time it registers the voice."""
        if states.get("focus_profile") is None:enrollment_click()
        elif states["phase"] in ("listen","draining"):
            states["focus_toggle_after_drain"]=True
            if states["phase"]=="listen":finish()
        elif states["phase"] in ("ready","review"):
            states["focus_on"]=not states["focus_on"]
            status.set("自分の声を優先します。声の合図は、登録した声か確かめてから入れます。" if states["focus_on"] else "自分の声の優先をやめました。")
        render_focus()

    def forget_focus():
        if states["phase"] in ("ready","review"):
            states.pop("focus_profile",None)
            states["focus_on"]=False
            status.set("登録した声を消しました。")
            render_focus()

    def voice_in_use():
        return states.get("focus_profile") if states["focus_on"] else None

    if focus_there:
        focus_btn=ttk.Checkbutton(setting("自分の声を優先する",focus_line),text="自分の声を優先",variable=focus_ui,command=set_focus,state="disabled",style="Switch.TCheckbutton")
        focus_btn.grid(row=0,column=1,sticky="e",padx=(0,px(look.WORD-2)))
        focus_btn.master.pack_configure(pady=(px(12),0))
        focus_panel=ttk.Frame(sheet);focus_panel.pack(fill="x",pady=(0,px(5)))
        ttk.Button(focus_panel,textvariable=enroll_label,command=enrollment_click).pack(side="left")
        forget_btn=ttk.Button(focus_panel,text="登録した声を消す",command=forget_focus,state="disabled")
    # The one round button. Its pictures are made once, for every state and every step of the voice.
    dials=[look.draw(lambda small=small:look.dial(small)) for small in (False,True)]
    states["level"]=[0.0]
    sounding={"level":0.0,"at":0.0,"shown":None}
    def render_mic():
        dial=dials[view["flat"]]
        phase=states["phase"]
        enabled=states["enabled"]
        going=phase=="delivery" and states.get("stream") is not None
        disabled=phase in ("loading","draining","delivery","error","enrolling","embedding")
        now=time.monotonic()
        kind,step="idle",0
        if "change" in states:kind,label="work","マイクを替えています"
        elif phase=="listen":kind,label="listen","聞き取りを止める"
        elif going:kind,label="listen","入力を確認中"
        elif phase=="enrolling":kind,label="listen","声を録音中"
        elif phase=="embedding":kind,label="work","声を処理中"
        elif phase=="draining":kind,label="work","認識中"
        elif phase=="loading":kind,label="wait","準備中"
        elif phase=="delivery":kind,label="work","入力を確認中"
        elif phase=="error":kind,label="trouble","利用できません"
        else:
            kind="trouble" if states.get("mic_bad") else "idle" if enabled else "muted"
            label="聞き取りを始める" if phase=="ready" else "聞き取りを再開"
        if kind=="listen":
            # The line rises with the voice at once and falls in a quarter of a second. It tells that something is heard.
            heard,states["level"][0]=states["level"][0],0.0
            loud=min(1.0,max(0.0,(20*math.log10(heard+1e-6)+56)/36))
            sounding["level"]=max(loud,sounding["level"]-(now-sounding["at"])*4)
            step=round(sounding["level"]*look.STEPS)
            # The text has arrived: a tick, until the next word is said.
            if now<states.get("ticked",0) and step<3:kind,step="done",0
        elif kind=="idle" and now<states.get("ticked",0):kind="done"
        elif kind in ("work","wait"):step=int(now*10)%len(dial[kind])
        sounding["at"]=now
        showing=(kind,step,label,disabled)
        if showing==sounding["shown"]:return
        sounding["shown"]=showing
        plain,over,held=dial[kind][step] if isinstance(dial[kind],list) else dial[kind]
        power.configure(text=label,image=(plain,"focus",held,"active",over),state="disabled" if disabled else "normal")
        text=label if disabled else f"{label}（Space）"
        if mic_help_text.get()!=text:mic_help_text.set(text)
    def mic_stop():
        states.update(enabled=False,explicit=False)
        for key in ("awaiting","asked","words_on"):states.pop(key,None)
        # A registration asked for earlier must not open the microphone after it was turned off.
        states.pop("focus_after_drain",None)
        if states["phase"] in ("enrolling","embedding"):cancel_enrollment()
        end_recording()
        panel=states.get("preview")
        if panel:panel["state_line"].set(states.get("open") or CHECK)
        status.set(MIC_OFF)
    def mic_click(returning=True):
        if states["phase"]=="listen":
            mic_stop()
        elif states["phase"] in ("ready","review") and ready and not states.get("busy"):
            states.update(enabled=True,explicit=True,idle=None,pressed=time.monotonic())
            # Give the window back to the field the user was in.
            back=states["blind"] or states["spot"]
            if returning and windows.mine(windows.front()) and windows.alive(back):
                windows.bring(back)
            if states.get("looking"):
                states["asked"]=True
                status.set(LOOKING)
            elif not states.get("mic_bad"):start()
            # It may have been connected since then, or another one was.
            else:look_for_microphones(True)
        render_mic()
    # Keep the native button, command, keyboard traversal and text description.
    # ttk's image-only compound setting hides only the visible inline text.
    ttk.Style(ui).layout("Dial.TButton",[("Button.label",{"sticky":"nswe"})])
    power=ttk.Button(bar,image=dials[True]["wait"][0][0],text="準備中",compound="image",command=mic_click,cursor="hand2",style="Dial.TButton")
    power.bind("<ButtonPress-1>",unmeant,add="+")
    by_itself_ui=tk.BooleanVar(value=states["by_itself"])
    def by_itself_changed():
        on=states["by_itself"]=bool(by_itself_ui.get())
        if states.pop("first",None):arrange()
        # A recording that began by itself ends with it.
        if not on and not states["explicit"]:end_recording()
        if not on and states.get("rolling") is None:
            states["explicit"]=False
            states.pop("again",None)            # also after 消す
        # The button has ended the recording, or the setting. 消す goes on in a chat only.
        if on and not states["explicit"]:states.update(enabled=True,idle=None,silent_end=True,meant=False)
        text="チャットの欄にカーソルを置くと、聞き取りを始めます。" if on else "マイクのボタンを押した時だけ、聞き取ります。"
        try:save_setting(config,"listen_in_chats",on)
        except OSError:text,on="設定を保存できませんでした。もう一度切り替えると、保存し直します。",None
        # Why there is no listening at all is more important, and stays.
        # What else is to be told comes back after this.
        if on is None or states["phase"]!="error" and not states.get("mic_bad"):(warn if news else status.set)(text)
    ttk.Checkbutton(setting("チャットの欄で自動で聞く","ChatGPT、Claude、Codex、Antigravity、Gemini だけです。"),text="チャットの欄で自動で聞く",
                    variable=by_itself_ui,command=by_itself_changed,style="Switch.TCheckbutton").grid(row=0,column=1,sticky="e",padx=(0,px(look.WORD-2)))
    signal_line=tk.StringVar()
    signals_button=ttk.Button(setting("合図とキー",signal_line),text="変える",command=open_signals)
    signals_button.grid(row=0,column=1,sticky="e")
    show_signals()
    direct_ui=tk.BooleanVar(value=states["direct"])
    def direct_changed():
        states["direct"]=bool(direct_ui.get())
        try:
            save_setting(config,"direct_input",states["direct"])
        except OSError:
            pass
        panel=states.get("preview")
        held=panel is not None and panel["has_body"]()
        if states["direct"] and panel is not None and not held and states["phase"] in ("listen","draining"):
            states.pop("preview")["dismiss"]()
        back=states["blind"] or states["spot"]
        if states["direct"] and not held and windows.mine(windows.front()) and windows.alive(back):
            # The click brought this window to the front. The words are meant for the field before it.
            windows.bring(back)
        status.set("話した文を先に見せて、確かめてから入れます。" if not states["direct"] else
                   BOX_FIRST if held else "話した文を、カーソルのある欄へそのまま入れます。送信はしません。")
    ttk.Checkbutton(setting("話した文をそのまま入れる","確かめる画面を出さずに、欄へ入れます。"),text="話した文をそのまま入れる（OKなし）",
                    variable=direct_ui,command=direct_changed,style="Switch.TCheckbutton").grid(row=0,column=1,sticky="e",padx=(0,px(look.WORD-2)))
    colour_ui=tk.StringVar(value=look.colour)
    colour_name=tk.StringVar(value=COLOURS[colour_ui.get()]["name"])
    not_saved="設定を保存できませんでした。同じ色をもう一度押すと、保存し直します。"
    def colour_changed():
        chosen=colour_ui.get()
        if chosen!=look.colour:
            colour_name.set(COLOURS[chosen]["name"])
            look.wear(chosen)
            for key,dot in dots.items():dot.configure(takefocus=key==chosen)
        elif settings(config).get("colour")==chosen:return
        try:save_setting(config,"colour",chosen)
        except OSError:status.set(not_saved)
        else:
            if status.get()==not_saved:status.set("設定を保存しました。")
    colours=ttk.Frame(setting("色",colour_name),name="colours")
    colours.grid(row=0,column=1,sticky="e",padx=(0,px(look.WORD-6)))
    dots={key:ttk.Radiobutton(colours,text=own["name"],value=key,variable=colour_ui,command=colour_changed,cursor="hand2",takefocus=key==look.colour,
                              style=key+".Colour.TRadiobutton") for key,own in COLOURS.items()}
    def next_colour(event,step):
        """One stop of the Tab key for all of them. The arrows go from one to the next and choose it."""
        names=list(dots)
        dot=dots[names[(names.index(str(event.widget.cget("value")))+step)%len(names)]]
        dot.focus_set()
        dot.invoke()
        return "break"
    for dot in dots.values():
        dot.pack(side="left")
        # Tk gives the keyboard to no widget that the Tab key passes by. The arrows go on from the colour that was clicked.
        dot.bind("<Button-1>",lambda event:(event.widget.state(["readonly"]),event.widget.focus_set())[1])
        # Whoever comes back from another window has pressed no key: only leaving the colour itself ends it.
        dot.bind("<FocusOut>",lambda event:None if panel.winfo_viewable() and panel.focus_lastfor() is event.widget else event.widget.state(["!readonly"])and None)
        for key,step in (("<Left>",-1),("<Up>",-1),("<Right>",1),("<Down>",1)):dot.bind(key,lambda event,step=step:next_colour(event,step))
    mic_help_text=tk.StringVar(value="")
    shape(True)
    mic_tip=None
    mic_tip_after=None
    mic_pointer=False
    mic_focused=False
    def hide_mic_hint():
        nonlocal mic_tip,mic_tip_after
        if mic_tip_after is not None:
            ui.after_cancel(mic_tip_after)
            mic_tip_after=None
        if mic_tip is not None:
            mic_tip.destroy()
            mic_tip=None
    def show_mic_hint():
        nonlocal mic_tip,mic_tip_after
        mic_tip_after=None
        if mic_tip is not None or not (mic_pointer or mic_focused) or not power.winfo_viewable():
            return
        # The strip has no room for it.
        if not view["large"]:return
        # A placed label stays in the current Tk window. It does not create a
        # new activation target or cause the row to move beneath the pointer.
        mic_tip=ttk.Label(ui,name="tip",textvariable=mic_help_text,style="Tip.TLabel",padding=(px(8),px(4)),takefocus=False)
        width,height=mic_tip.winfo_reqwidth(),mic_tip.winfo_reqheight()
        x=max(0,min(power.winfo_rootx()-ui.winfo_rootx()+(power.winfo_width()-width)//2,ui.winfo_width()-width-px(8)))
        y=power.winfo_rooty()-ui.winfo_rooty()+power.winfo_height()+5
        if y+height>ui.winfo_height():
            y=max(0,y-power.winfo_height()-height-10)
        mic_tip.place(x=x,y=y)
        mic_tip.lift()
    def mic_hint_event(kind,inside):
        nonlocal mic_pointer,mic_focused,mic_tip_after
        if kind=="pointer":mic_pointer=inside
        else:mic_focused=inside
        if not (mic_pointer or mic_focused):
            hide_mic_hint()
        elif mic_tip is None and mic_tip_after is None:
            mic_tip_after=ui.after(300 if mic_focused else 420,show_mic_hint)
    for event,kind,inside in (("<Enter>","pointer",True),("<Leave>","pointer",False),
                               ("<FocusIn>","focus",True),("<FocusOut>","focus",False)):
        power.bind(event,lambda event,kind=kind,inside=inside:mic_hint_event(kind,inside),add="+")
    def keep(text):
        """Into 以前の本文, until the program is closed."""
        text=text.strip()
        if text and unchecked and unchecked[-1]==text:unchecked[-1]=Seen(text)
        elif text:unchecked.append(Seen(text))
    def show_last_approved():
        if not (last_approved or unchecked or rescued):return
        for key in ("unsure","rescued"):states.pop(key,None)
        if RESCUED in news:
            news.remove(RESCUED)
            states.pop("told",None)
        review=tk.Toplevel(ui);review.title("以前の本文")
        review.geometry(f"{px(620)}x{px(420)}")
        review.transient(ui)
        ttk.Label(review,text="選んでコピーできます。",style="Sub.TLabel").pack(anchor="w",padx=px(32),pady=(px(20),px(8)))
        pages=[]
        if last_approved and (not unchecked or last_approved!=unchecked[-1]):pages.append(("最後に入れた本文",last_approved))
        pages+=[("前の本文" if i==1 else f"前の本文 {i}",text) for i,text in enumerate(reversed(unchecked),1)]
        pages+=[("前回の本文" if i==1 else f"前回の本文 {i}",text) for i,text in enumerate(reversed(rescued),1)]
        body=tk.Text(review,wrap="char",**look.sheet(15))
        body.pack(fill="both",expand=True,pady=(0,px(16)))
        look.scrolled(body)
        for i,(label,text) in enumerate(pages):
            body.insert("end",("\n\n" if i else "")+label+"\n",("name",))
            body.insert("end",text)
        body.tag_configure("name",font=look.font(12))
        look.inks(body,name=("foreground","dim"))
        body.configure(state="disabled")
        review.bind("<Escape>",lambda _:review.destroy())
        look.title(review)
    def waiting_texts():
        """Everything that is in no field yet, or may not be. Seen: the next start does not speak of it, it only stands in the list. Again: once, and not for ever"""
        panel,going,parts=states.get("preview"),states.get("handoff"),states.get("assembly")
        body=panel["everything"]() if panel else ""
        # The question is still open whether this one went in. It stands in the list already.
        asked=bool(states.get("pasted")) and bool(unchecked) and unchecked[-1].strip()==body.strip()
        unsure=[tx.text for tx in states.get("unsure",())]
        now=[*(text for text,_ in states["said"]),*([going[0].text] if going and going[1] else []),*([body] if body and not asked else []),
             # Whoever speaks for minutes without a pause has no body yet.
             *([parts.preview()] if parts is not None and parts.fragments else [])]
        return [*(Again(text) if isinstance(text,Seen) or not states.get("rescued") else text for text in rescued),
                *(str(text) if any(one in text for one in unsure) else text for text in unchecked),"\n".join(filter(None,now))]
    stumbles=set()
    def stumbled(kind,exc,trace):
        """Something in here failed. The window goes on, and the next look at everything comes in a moment."""
        last=trace
        while last is not None and last.tb_next is not None:last=last.tb_next
        place=(kind,last and (last.tb_frame.f_code,last.tb_lineno))
        if place not in stumbles:       # It may happen again forty times a second.
            stumbles.add(place)
            note_error(data,VERSION,exc,trace)
        if status.get()!=STUMBLED:
            status.set(STUMBLED)
            try:show_words()            # tick may not get that far
            except Exception:pass
    ui.report_callback_exception=stumbled
    returns_ui=tk.BooleanVar(value=states["returns"])
    def returns_changed():
        on=states["returns"]=bool(returns_ui.get())
        text="本文を閉じるたびに、小さい窓を真ん中の下へ戻します。" if on else "小さい窓は、置いた場所に残ります。"
        try:save_setting(config,"returns_to_middle",on)
        except OSError:text+="設定は保存できませんでした。"
        status.set(text)
    back_button=ttk.Button(setting("自動で真ん中の下に戻る","本文を閉じるたびに、小さい窓が戻ります。"),text="いま戻す",command=put_back)
    back_button.grid(row=0,column=1,sticky="e",padx=(0,px(4)))
    ttk.Checkbutton(back_button.master,text="自動で真ん中の下に戻る",variable=returns_ui,command=returns_changed,style="Switch.TCheckbutton").grid(row=0,column=2,sticky="e",padx=(0,px(look.WORD-2)))
    history_button=ttk.Button(setting("以前の本文"),text="開く",command=show_last_approved)
    history_button.grid(row=0,column=1,sticky="e")
    last_result=LastResult(sheet,ttk,look)
    last_result.frame.pack(fill="x",pady=(px(12),0),padx=px(look.WORD))
    render_mic()
    def preview():
        """The body. It belongs to no field: OK enters it where the cursor is then."""
        if states.get("preview") is not None:return states["preview"]
        # open: a question or warning that stays above the body until an OK answers it.
        # pasted: the body still holds a text that has been pasted and was not found again.
        for key in ("open","pasted","confirm","asked_for"):states.pop(key,None)
        win=ttk.Frame(review_slot)
        state_line=tk.StringVar(value=FRESH)
        state_line.trace_add("write",lambda *_:view.update(voice="state",told=time.monotonic()))
        buttons=ttk.Frame(win);buttons.pack(side="bottom",fill="x",padx=(px(32-look.WORD),px(28)),pady=(px(12),px(20)))
        pending_ui=ttk.Frame(win)
        pending_line=tk.StringVar()
        ttk.Label(pending_ui,textvariable=pending_line,wraplength=px(440),style="Sub.TLabel").pack(side="left",fill="x",expand=True)
        drafted=[""]
        def show_draft(value):
            drafted[0]=value
            if (value and states["phase"]=="listen" and not states.get("confirming") and not reaching() and states.get("confirm")!=visible_text()
                    and not (view["works"] and windows.mine(windows.front()))):
                # The user speaks and looks at another window. Leave the view free.
                if review_slot.winfo_manager():hide_review()
        editor=tk.Text(win,name="body",height=4,wrap="char",undo=True,**look.sheet(20))
        look.inks(editor)
        editor.pack(fill="both",expand=True,pady=(px(10),0))
        look.scrolled(editor)
        boundary=ReviewBoundary()
        original=[]
        words=WordBar(win,editor,lambda:functools.reduce(lambda a,b:a+follows(a,b)+b,original,""),glossary,tk,ttk,look,dictionary_changed)
        words.frame.pack(side="bottom",fill="x",padx=(px(32),px(look.EDGE-look.WORD)),pady=(px(12),0),before=editor)
        def visible_text():
            return editor.get("1.0","end-1c")
        def refresh_pending():
            if boundary.waiting:
                if not pending_ui.winfo_manager():
                    pending_ui.pack(side="bottom",fill="x",padx=(px(32),px(look.EDGE-look.WORD)),before=editor)
                tail=" ".join(boundary.waiting)
                pending_line.set("まだ本文に足していない文　"+tail[:48]+("…" if len(tail)>48 else ""))
            else:
                pending_ui.pack_forget()
        def add_to_body(existing, updated, raw):
            original.append(raw)
            editor.edit_separator()
            editor.insert("end-1c",updated[len(existing):])
            editor.edit_separator()
            if editor.focus_get()!=editor:
                editor.see("end")
        def include_waiting():
            if boundary.frozen is not None:return
            raw=boundary.take_waiting()
            if raw:
                existing=visible_text()
                add_to_body(existing,boundary.include(existing,raw),raw)
            refresh_pending()
        def review_waiting():
            from tkinter import messagebox
            snapshot=tuple(boundary.waiting)
            states["confirming"]=True
            try:
                accepted=messagebox.askyesnocancel("打聞",
                    "直している間に届いた文です。本文の最後に足しますか？\n\n"+" ".join(snapshot),
                    parent=ui)
            finally:
                states["confirming"]=False
            if accepted is not None and status.get()==STILL_WAITS:status.set(mic_text() if states["phase"]=="listen" else STOPPED+GO_ON)
            if tuple(boundary.waiting)==snapshot and states.get("preview",{}).get("win")==win:
                if accepted is True:
                    include_waiting()
                    state_line.set(states.get("open") or "本文の最後に足しました。確認して、「入れる」を押してください。")
                elif accepted is False:
                    keep(boundary.take_waiting())
                    refresh_pending()
                    state_line.set(states.get("open") or "足していません。設定の「以前の本文」に残っています。")
        ttk.Button(pending_ui,text="足すか選ぶ",command=review_waiting,style="TButton").pack(side="right")
        def append(txt,started=None):
            show_draft("")
            if state_line.get().endswith((SOON,SOON_AWAY)):state_line.set(states.get("open") or FRESH)
            existing=visible_text()
            txt=boundary.before_edit_phrase(existing,txt)
            updated=boundary.incoming(existing,txt,started)
            if updated is not None:
                add_to_body(existing,updated,txt)
                states["grown"]=time.monotonic()
            refresh_pending()
        def observe_edit():
            before,now=boundary.expected,visible_text()
            boundary.observe(now)
            # Who corrects the text has read it. What the program adds is expected already.
            if boundary.expected!=before and now.strip() and states.get("confirm")==before:states["confirm"]=now
        editor.bind("<KeyRelease>",lambda _:observe_edit(),add="+")
        editor.bind("<<Modified>>",lambda _: (editor.edit_modified(False),observe_edit()) if editor.edit_modified() else None,add="+")
        def hide_review():
            # The keyboard must not stay in a body that nobody sees. It comes back with the body.
            last=str(ui.tk.call("focus","-lastfor","."))
            if review_slot.winfo_manager():view["typed"]=last==str(editor)
            if last.startswith(str(win)):keyboard(ui)
            review_slot.pack_forget()
            arrange()
        def show_review():
            view["manual"]=False
            if not review_slot.winfo_manager():
                view["works"]=False
                review_slot.pack(fill="both",expand=True)
                # Tk hands it over as soon as the body has its place on the screen.
                if view["typed"] and str(ui.tk.call("focus","-lastfor","."))==".":keyboard(editor)
            arrange()
        def dismiss_review():
            hide_review()
            win.destroy()
        def reject():
            if states["phase"] not in ("delivery","verify"):
                cancel()
        def freeze(on):
            state="disabled" if on else "normal"
            editor.configure(state=state)
            go.configure(state=state)
        def waits(message):
            """A text that has been pasted and was not found again is not said to be missing. Pressing as told would enter it twice."""
            there=states.get("pasted") and message.startswith(NOT_YET) and (editor.tag_ranges("pasted") or states["pasted"].strip() in visible_text())
            return UNSURE+message[len(NOT_YET):] if there else message
        def deliver(clip=None,meant=None,going=False):
            """clip: the spoken OK. meant: what the button named when it was pressed, while the last sound was still on its way.
            going: the recording goes on, as after a spoken OK"""
            if states["phase"] not in ("listen","draining","review") or boundary.frozen is not None:
                return
            if "handoff" in states:
                state_line.set("前の文を入れています。終わってから、もう一度「入れる」を押してください。")
                return
            visible=visible_text()
            last_result.accept("OK" if clip is None else "音声OK")
            if clip is not None:
                gate=states.get("rolling")
                broken=(states["phase"]!="listen" or not gate or gate.fault or gate.closed or states.get("fault")
                        or states.get("confirming"))
                if not broken and not boundary.voice_ready(visible,clip):
                    last_result.refused("保留音声あり" if boundary.waiting else "本文を直した直後")
                    state_line.set(states.get("open") or (STILL_WAITS if boundary.waiting else ok_again()))
                    return
                if broken:
                    live=states["phase"]=="listen"
                    finish()
                    if live:status.set("声のOKを確かめられず、"+STOPPED+GO_ON)
                    last_result.refused("音声の区切り")
                    state_line.set(states.get("open") or NOT_YET+"本文を確認して、「入れる」を押してください。")
                    states["manual"]=True
                    return
            if clip is not None and states.get("pasted"):
                last_result.refused("前の文の確認待ち")
                state_line.set(states.setdefault("open",UNSURE_MORE))
                return
            states.pop("open",None)
            paste=states.get("paste")
            if paste is not None and paste.ticket is not None and time.monotonic()>=states.get("keyed",0)+Paste.WAIT and ("late" not in states or states.get("pasted")):
                # The user has looked at this text and wants to go on. Any other text has to wait:
                # a busy application would take it for the key before as well.
                states.pop("late",None)
                paste.settle()
                paste.restore(time.monotonic())
            dest,why=destination(clip is None)
            # The OK was said for the place that the button named then, from its first word to its last.
            named=[meant] if clip is None else [goal_at(at) for at in (clip.started if clip.ok_at is None else clip.ok_at,clip.ok_end) if at is not None]
            if dest is not None and any(one is not None and one.top!=dest.top for one in named):dest,why=None,"別のウィンドウ"
            if dest is None:
                last_result.refused(why)
                asked=states.get("blind_ok")
                if asked is not None:states["open"]=waits(ask_blind(asked.label))
                state_line.set(states.get("open") or waits(advice(why)))
                return
            try:
                final=boundary.freeze(visible)
            except ValueError as err:
                last_result.refused("本文確認")
                state_line.set(str(err))
                return
            if not final:
                last_result.refused("本文なし")
                state_line.set("まだ入れる文がありません。")
                return
            # The same text by hand, after the OK for it was refused: that was the voice of the user.
            if voice_in_use() is not None:(trust if clip is None and states.get("refused_ok")==visible else forget)(voice_in_use())
            states.pop("refused_ok",None)
            freeze(True)
            show_draft("")
            states["phase"]="delivery"
            if going and states.get("busy")=="clip":
                # The next sentence is being written just now. That begins again when this text has gone in.
                with states["audio_lock"]:states["rolling"].completed.appendleft(states["writing"])
            states["job"]+=1
            # Refused: the question is still open. handed() knows.
            for key in ("queued_ok","parted","confirm"):states.pop(key,None)
            if clip is not None:states["by"]="voice"
            if states.get("rolling") is not None and (going or clip is not None):
                # Somebody is there. The microphone does not close while the text is on its way.
                with states["audio_lock"]:states["rolling"].anew(time.monotonic())
            if clip is None and not going:
                stop()
                for key in ("rolling","audio_lock","words_on"):states.pop(key,None)
            # After a spoken OK the recording goes on. The next sentence may have begun already.
            status.set(dest.label+" に入れています…")
            # A second press after the warning about the copied content, and no newer copy since.
            agreed=clip is None and states.get("overwrite") is not None and states.pop("overwrite")==stamp()
            states["handoff"]=(Handoff(final,dest,time.monotonic(),discard=agreed),False)
            hide_review()
        def restore():
            boundary.frozen=None
            freeze(False)
        def settled(going=False):
            queued,meant=states.pop("queued_ok",None) or (None,None)
            if queued is None:return
            # A question that has come since the press is not answered by it.
            for key,then in zip(("blind_ok","overwrite"),states.pop("agreed",(None,None))):
                if states.get(key)!=then:states.pop(key,None)
            if finish_review(queued, visible_text(), states.get("fault"), boundary.waiting):
                deliver(meant=meant,going=going)
            else:
                last_result.refused("認識結果の更新")
                # That a part of the sound is missing has just been told.
                if not states.get("fault"):state_line.set(states.get("open") or STILL_WAITS if boundary.waiting else states.get("open") or ADDED)
        def ok(read=None,over=None):
            """read: a key was pressed, perhaps in another window, and this is what had stood above the body long enough to be read. over: that window"""
            phase=states["phase"]
            goal,read_before=over or states["blind"] or states["spot"],states.pop("confirm",None)
            states["by"]="click" if read is None else "key"
            def at_once():
                deliver(meant=goal,going=True)
                # Refused. For a key that is told where the key is.
                if read is None and "handoff" not in states:asks()
            # A press agrees only to the question that is on the screen.
            shown=state_line.get() if read is None else read
            if ADVICE[COPY_LOST] not in shown:states.pop("overwrite",None)
            if NO_FIELD not in shown:states.pop("blind_ok",None)
            if read is not None and phase in ("listen","draining","review"):
                # The question whether to add what waits comes only to who sees this window. And the text may be in the field already.
                known=not states.get("pasted") or read.startswith(UNSURE) or bool(states.get("open")) and states["open"] in read
                wrong=STILL_WAITS if boundary.waiting else "" if known else states.setdefault("open",UNSURE_MORE)
                if wrong:
                    last_result.accept("OK")
                    last_result.refused("保留音声あり" if boundary.waiting else "前の文の確認待ち")
                    state_line.set(wrong)
                    return
                if quiet():return deliver(meant=over,going=True)
            elif stays_open() and boundary.waiting:
                # The microphone stays open here as well. What waits is chosen first.
                last_result.accept("OK")
                last_result.refused("保留音声あり")
                state_line.set(STILL_WAITS)
                return asks()
            elif quiet() and stays_open():return at_once()
            # The second press is for the text that the first one has completed. What was said since then is the next text.
            if stays_open(read is not None) and not boundary.waiting and read_before==visible_text() and (states.get("busy")!="clip" or "asked_for" in states) and "parted" not in states:
                return at_once()
            if phase in ("listen","draining"):
                last_result.accept("OK")
                states["queued_ok"]=visible_text(),goal
                states["agreed"]=states.get("blind_ok"),states.get("overwrite")
                if phase=="listen":
                    if stays_open(read is not None) and not boundary.waiting:
                        with states["audio_lock"]:states["parted"]=states["rolling"].part(time.monotonic())
                        status.set(UP_TO_HERE)
                    else:finish()
                state_line.set("残りの音声を処理しています…")
            elif phase in ("enrolling","embedding"):
                status.set("録音が終わってから、もう一度「入れる」を押してください。")
            elif phase=="review":
                if boundary.waiting:
                    last_result.accept("OK")
                    last_result.refused("保留音声あり")
                    state_line.set(STILL_WAITS)
                    review_waiting()
                    return
                deliver(meant=over)
        go=ttk.Button(buttons,text="入れる",command=ok,style="Wait.TButton")
        go.pack(side="right")
        once=[0.0,None]         # until when the rest of a double click does not count, and after which change of the window that was
        def too_soon(event):
            """These may stand where the strip had its buttons. Whoever has just pressed one of them there means that one again."""
            now,here=time.monotonic(),same_spot(event,False)
            # The second half of a double click is no answer to the question that the first one has brought.
            if event.widget is go and state_line.get().endswith(states.get("open") or ADDED) and now-view["told"]<0.6:return "break"
            if event.widget is go and states.get("grown",0.0)>now-behind(event) and states["phase"]=="listen" and visible_text().strip() and not states.get("open") and not states.get("pasted"):
                # As with a key: this sentence has come since the click.
                state_line.set(ADDED)
                asks()
                return "break"
            if not here and now-view["changed"]>=0.6 and now>=once[0]:return None
            # Only the first one of them: who presses again and again gets through.
            if here or once[1]!=view["changed"]:once[:]=now+0.6,view["changed"]
            view.update(pressed=None,works=True)
            state_line.set((states["open"]+"\n" if states.get("open") else "")+(SOON if event.widget is go else SOON_AWAY))
            return "break"
        go.bind("<ButtonPress-1>",too_soon)
        away=ttk.Button(buttons,text="消す",command=reject,style="TButton")
        away.pack(side="left")
        away.bind("<ButtonPress-1>",too_soon)
        def name(label):
            """The button tells where the text goes. It has its line of gold when it can go there."""
            text=fitting(label,px(200),15)+" に入れる" if label else "入れる"
            if str(go.cget("text"))!=text:go.configure(text=text,style="Hero.TButton" if label else "Wait.TButton")
        # The first Esc is for a marked word, not for the whole body.
        editor.bind("<Escape>",lambda _: (words.cancel() or reject(),"break")[1])
        editor.bind("<Control-Return>",lambda _: (ok(),"break")[1])
        win.pack(fill="both",expand=True)
        def has_body():
            return bool(visible_text().strip()) or bool(boundary.waiting)
        states["preview"]=dict(win=win,append=append,deliver=deliver,ok=ok,restore=restore,state_line=state_line,
                               draft=show_draft,settled=settled,dismiss=dismiss_review,show=show_review,waits=waits,
                               mark=lambda:editor.tag_add("pasted","1.0","end-1c"),marked=lambda:bool(editor.tag_ranges("pasted")),
                               everything=lambda:"\n".join(filter(None,(visible_text().strip()," ".join(boundary.waiting).strip()))),
                               has_body=has_body,text=visible_text,untouched=lambda:not has_body(),
                               held=lambda:bool(boundary.waiting),hide=hide_review,
                               words=lambda:drafted[0] or visible_text()[-200:],drafted=lambda:drafted[0],name=name,go=go)
        view.update(manual=False,typed=False)
        return states["preview"]

    def stamp():
        paste=states.get("paste")
        try:
            return paste.clipboard.api.GetClipboardSequenceNumber() if paste is not None else None
        except Exception:
            return None

    def destination(button):
        """Where an OK enters now: the field with the cursor, or from the own window the one before it.

        A window that tells nothing about its fields is used only after a second press for that window.
        """
        agreed=states.pop("blind_ok",None)
        if windows.mine(windows.front()):
            spot,why=states["blind"] or states["spot"],"入れる欄が未選択"
            if not windows.alive(spot):return None,why
        else:
            spot,why=windows.look()
            if why==UNSEEN:spot=windows.unseen()
        if spot is not None and spot.blind and (not button or agreed!=spot):
            states["blind_ok"]=spot
            return None,UNSEEN
        return spot,why

    def warmup():
        try:
            import numpy as np
            mics["listed"]=glance()
            import sounddevice as sd
            engine=load_engine(ROOT/"engine",model_path())
            devices=microphones(sd)
            # Neither the window nor the first sentence need wait for these.
            reader.words("あ")
            glossary.rules()
            results.put(("ready",(np,sd,engine,devices),None))
        except Exception as e:
            note_error(data,VERSION,e)
            results.put(("error",(why_not_ready(e),f"{type(e).__name__}　{e}"),None))
    def list_anew():
        """The list of the microphones is made when the sound system starts. So it starts anew. No recording is open now."""
        sd=ready["val"][1]
        try:
            mics["listed"]=glance()
            try:sd._terminate()
            except Exception:pass       # it had not started the last time
            try:sd._initialize()
            except Exception:           # Windows may be busy with the change
                time.sleep(.5)
                sd._initialize()
            mics["noted"]=None
            return microphones(sd)
        except Exception as e:
            # It tries again every few seconds. The same failure is written down once.
            if mics.get("noted")!=repr(e):note_error(data,VERSION,e)
            mics.update(noted=repr(e),listed=None,again=time.monotonic()+2)       # it tells nothing: look again soon
            return []
    def look_again():
        results.put(("microphones",list_anew(),None))
    def let_go(stream):
        """It may be dead already."""
        for end in (stream.abort,stream.close):
            try:end()
            except Exception:pass
    def change_over(stream,token,choose,former,listen):
        """Away from the window: to let go of a dead microphone and to open a wireless one can take seconds."""
        devices,taken=[],None
        try:
            if stream is not None:let_go(stream)
            for wait in (0,1):
                time.sleep(wait)        # one that has only just been connected may not open the first time
                devices=list_anew()
                places,failed=choose(devices),False
                for place in places:
                    if states.get("change") is not token:return         # nobody waits for it any more
                    if failed and not wait and not like(devices[place][1],former):break         # the better one gets its second try first
                    try:
                        taken=place,listen(devices[place][0])
                        break
                    except Exception as e:
                        failed=True
                        note_error(data,VERSION,e)
                if taken or not places and mics["listed"] or states.get("change") is not token:break
        finally:results.put(("changed",(token,devices,taken),None))
    def look_around():
        """Once a second: has a microphone come or gone? Nothing is opened for that."""
        while not exiting.wait(LOOK_AROUND):glance()
    def stop():
        states.pop("change",None)
        stream=states.pop("stream",None)
        if stream is None:return
        try:
            stream.abort()
        except Exception:
            states["fault"]=True
        finally:
            try:
                stream.close()
            except Exception:
                states["fault"]=True
    def cancel():
        if states["phase"] in ("enrolling","embedding"):
            # A registration begun over this text ends with it.
            stop_enrollment()
            enrolled()
        # The text of the last click is in the field. What is being said now is the next one.
        if ("asked_for" in states and (talking() or states["phase"]=="draining" or states.get("busy")=="clip")
                and own_body("本文を消しました。設定の「以前の本文」に残っています。")):return
        # It goes on as after a text that has gone in: the next sentence need not wait for the button.
        # The same after a recording that nobody has turned off, as when the user had to look whether the text is there.
        # Not when the microphone is gone. After a long silence, or when it has not listened yet, only in a chat: elsewhere the button does it.
        goal=states["blind"] or states["spot"]
        going=states["phase"]=="listen" or (states["phase"] in ("review","draining") and states["enabled"] and states.get("asked") in (None,"voice","words")
            and states["by_itself"] and ("awaiting" not in states or is_there(glance())) and (not states.get("silent_end",True) or goal is not None and goal.chat))
        # The microphone stays open: the next word may come at once.
        on=stays_open(True)
        if on:
            with states["audio_lock"]:states["rolling"].clear(time.monotonic())
        else:stop()
        # What waited for this recording was asked for with it. Who has just pressed the button for listening still wants that.
        for key in ("focus_after_drain","late","awaiting","words_on","parted","confirm","asked_for","beside"):states.pop(key,None)
        if states.get("asked") in ("voice","words"):states.pop("asked")
        states["job"]+=1
        if states.pop("queued_ok",None) is not None:last_result.refused("取り消し")
        states.pop("refused_ok",None)
        if voice_in_use() is not None:forget(voice_in_use())
        p=states.pop("preview",None)
        # The words of a sentence that is being said are not lost either.
        body="\n".join(filter(None,(p["everything"](),p["drafted"]()))) if p is not None else ""
        if p is not None:
            # A button pressed by mistake, or an Esc for the input method, must not cost a text.
            keep(body)
            p["dismiss"]()
        states["said"].clear()
        now=time.monotonic()
        if on:
            states.update(phase="listen",idle=None,assembly=PhraseAssembly(),manual=False,silent_end=False,worded=None,away=None,renew=True)
            if goal is not None and not goal.chat:states["entered"]=True
        else:
            for key in ("rolling","audio_lock","assembly"):states.pop(key,None)
            states.update(phase="ready" if ready else "loading",idle=None,auto_due=now+0.8)
            # Turned on by hand: that counts again when it goes on now, and not when a microphone comes much later.
            states["meant"]=going and (states["explicit"] or states.get("meant",False))
            if not states.get("asked"):states["explicit"]=False
        told="本文を消しました。"+("設定の「以前の本文」に残っています。" if body else "" if going else GO_ON)
        states.update(unread=told,gone=(told,now+4))
        if going:
            if not on:states["again"]=now+0.3
            # Without the OK the next words go to the field that was in front.
            if states["direct"] and windows.mine(windows.front()) and windows.alive(goal):windows.bring(goal)
        else:states.pop("again",None)
        status.set(told)
    def decode(clip,rate,job,part=None,voice=None):
        try:
            engine=ready["val"][2]
            text,accepted=decode_clip(engine,clip,rate,part is not None,glossary.rules(),voice)
            results.put(("chunk" if part is None else "draft",
                         (text,accepted,clip) if part is None else (part,text),job))
        except Exception as e:
            results.put(("chunk_error" if part is None else "draft_error",str(e),job))
    # The model keeps memory for every thread that has ever called it, also after the thread has
    # ended. So one thread does all the work; a new one for each sentence made the process grow.
    work=queue.Queue()
    def worker():
        while True:
            job,args=work.get()
            try:job(*args)
            except Exception as exc:note_error(data,VERSION,exc)
    def stays_open(key=False):
        """Does the microphone stay open when 入れる is pressed? Not for whoever wants to press the button for every text. key: it was a key"""
        gate=states.get("rolling")
        return (states["phase"]=="listen" and (key or states["by_itself"]) and gate is not None and not (gate.closed or gate.fault)
                and not states.get("fault") and "change" not in states)

    def so_far():
        """Every word from before the press is text now. The recording goes on."""
        states.pop("parted")
        former=states.pop("beside","")          # what was said about the text before, which the press has not entered
        final=states["assembly"].flush()
        if final:phrase(*final,ok=True)
        panel=states.get("preview")
        if panel is not None and panel["has_body"]():
            panel["draft"]("")
            panel["settled"](True)
            if "handoff" not in states:
                if former:panel["state_line"].set(BESIDE+panel["state_line"].get())
                asks()
        else:
            if states.pop("queued_ok",None) is not None:last_result.refused("本文なし")
            if panel is not None:panel["state_line"].set(FRESH)
            if status.get()==UP_TO_HERE:status.set(former or NO_BODY)

    def finish():
        if states["phase"]!="listen": return
        stop()
        states.pop("confirm",None)          # The next recording adds to this text.
        gate=states.get("rolling")
        if gate is not None:
            with states["audio_lock"]: gate.finish()
        states["phase"]="draining"
        status.set(DRAINING)

    def end_recording():
        """Now, or as soon as the text that is on its way has arrived: what was said until now is turned into text after the paste."""
        finish()
        if states["phase"]=="delivery" and states.get("rolling") is not None:
            stop()
            with states["audio_lock"]:states["rolling"].finish()

    def given_up():
        """The microphone does not open. Where listening may begin by itself it is tried again, and for 20 s after the button elsewhere as well."""
        now=time.monotonic()
        states.update(mic_bad=True,explicit=states["explicit"] and states["by_itself"] and now<states.get("pressed",0.0)+20,auto_due=now+5)

    def free():
        """The text is gone from here. Whoever wants to press the button for listening presses it for the next text as well."""
        states.update(phase="ready",idle=None,auto_due=0.0)
        if not states["by_itself"] and states.get("rolling") is None:
            states["explicit"]=False
            states.pop("awaiting",None)

    def mic_text():
        """What the strip says while the microphone is open."""
        panel=states.get("preview")
        return BOX_FIRST if states["direct"] and panel is not None and panel["has_body"]() else "聞き取り中。"

    def open_microphone(device,rate,gate,lock,clock):
        """-> the stream. What it hears goes to the gate."""
        np,sd=ready["val"][:2]
        def capture(frames,count,t,flags):
            now=time.monotonic()
            clock[0]=now
            try:
                lag=max(count/rate,t.currentTime-t.inputBufferAdcTime)
                with lock: capture_block(gate,np,frames,count,flags,now,now-lag)
                if count and count==len(frames):states["level"][0]=max(states["level"][0],float(np.sqrt(np.mean(frames*frames))))
            except Exception:
                with lock:gate.fail()
        stream=sd.InputStream(device=device,samplerate=rate,channels=1,dtype="float32",blocksize=max(1,rate//20),callback=capture)
        try:stream.start()
        except Exception:
            try:stream.close()
            except Exception:pass
            raise
        return stream

    def moved():
        """Is the list older than the last change? Then a number in it may mean another microphone."""
        there=glance()
        return there is not None and there!=mics["listed"]

    def look_for_microphones(asked=None):
        """asked: what is to be done when the list is there"""
        if not asked and time.monotonic()<mics["again"]:return
        states["looking"]=True
        if asked:
            states["asked"]=asked
            status.set(LOOKING)
        work.put((look_again,()))

    def wait_for_another(seconds):
        """The user was speaking. If another microphone is connected soon, that goes on."""
        states["awaiting"]={"until":time.monotonic()+seconds,"due":0.0,"explicit":states["explicit"],"listed":mics["listed"],"failed":[],
                            "known":{name for _,name,_ in ready["val"][-1]}}

    def right_one(there,now):
        """A text has gone in or away. Should another microphone be used from now on? Else nobody would notice before the next silence of a minute."""
        states.pop("renew")
        usual=there[0][there[1]][0] if there[1] is not None else ""
        # The user has made another one the usual one of Windows.
        if mics["last"]==USUAL and usual and usual!=mics["key"]:return True
        # While one only helps out: the right one may work again. To try that costs some seconds, so it is not done again and again.
        devices=ready["val"][-1]
        best=next((devices[k][1] for k in order(careful=True)(devices)[:1]),"")
        failed=[since for name,since in mics["silent"] if name==best or best==USUAL and usual and name.startswith(usual)]
        return bool(mics["standin"]) and best not in ("",mics["last"]) and (not failed or now-failed[-1]>=30*2**min((len(failed)-1)//2,4))

    def change_microphone(message,wanted=False):
        """The recording goes on with another microphone. What was said stays, and the sentence ends here.
        wanted: the one in use works, but another one is the right one"""
        stream,lock,clock,token=states.pop("stream",None),states["audio_lock"],[time.monotonic()],object()
        with lock:gate=states["rolling"].next(clock[0])
        states.update(rolling=gate,device_clock=clock,change=token,looking=True,wanted=wanted)
        choose=lambda devices:[*dict.fromkeys((*(order()(devices)[:1] if wanted else ()),*order(careful=True)(devices)))]
        work.put((change_over,(stream,token,choose,mics["standin"] or mics["real"],functools.partial(open_microphone,rate=states["rate"],gate=gate,lock=lock,clock=clock))))
        if message:warn(message)

    def changed(token,devices,taken):
        """The other microphone is open, or there is none."""
        if states.get("change") is not token:
            # The recording was ended in the meantime.
            if taken:let_go(taken[1])
            renewed(devices)
            return
        for key in ("change","looking"):states.pop(key,None)
        ready["val"]=(*ready["val"][:-1],devices)
        before=mics["real"]
        if taken:
            states["stream"]=taken[1]
            states["device_clock"][0]=time.monotonic()
            show_microphones(devices,taken[0])
            used(taken[0],not states.pop("wanted",False))
            choice_is_back()
            warn("マイクをつなぎ直しました。そのまま話してください。" if mics["real"]==before else f"マイクを「{called(mics['real'])}」に替えました。そのまま話してください。")
            return
        show_microphones(devices)
        over=states["rolling"].idle_expired(time.monotonic())       # the computer has slept in the meantime
        if not over:wait_for_another(CONNECT_SECONDS)
        states.update(meant=states["explicit"] and not over,silent_end=over,explicit=False,idle=states["spot"],fault=True)        # a word at the end may be missing
        end_recording()
        panel=states.get("preview")
        warn((MIC_SILENT if is_there(mics["there"]) else MIC_LOST)+("本文は残っています。" if panel is not None and panel["has_body"]() else "")+(GO_ON if over else CONNECT))

    def renewed(devices):
        """The list is new: somebody has asked for it, or a microphone has come or gone."""
        states.pop("looking",None)
        asked=states.pop("asked",None)
        waits=states.get("awaiting")
        if waits and waits["listed"]!=mics["listed"]:waits["listed"]=None      # from now on also when all is as it was
        elif waits:waits["known"]={name for _,name,_ in devices}
        old={name for _,name,_ in ready["val"][-1]}
        ready["val"]=(*ready["val"][:-1],devices)
        found=show_microphones(devices,new=[name for _,name,_ in devices if name not in old])
        there=box.current()>=0
        if found:choice_is_back()
        elif there and not mics["last"] and OTHER_MIC not in news and (asked or not old or get_microphone(config) in old):news.append(OTHER_MIC)
        if asked=="words":hear_signal(True)
        elif asked=="voice":enrollment_click(True)
        elif asked:start(again=True)
        elif there and states.pop("mic_bad",None):
            # What it said about the microphone is over.
            states["auto_due"]=0.0
            if states["phase"]=="ready" and "awaiting" not in states and (status.get().startswith((MIC_BAD,NO_DEVICE)) or status.get()==MIC_DENIED and not microphone_denied()):status.set(READY if states["enabled"] else MIC_OFF)

    def follow_microphones(now):
        """A microphone comes or goes while the program runs."""
        if not ready or states.get("looking"):return
        there,waits=mics["there"],states.get("awaiting")
        other=there is not None and there!=mics["listed"]
        if there is not None:
            here={name for name,_ in there[0]}
            # One that has gone is a new one when it comes back, also when it had stopped sending before.
            for gone in mics["known"]-here:mics["silent"]=[one for one in mics["silent"] if not one[0].startswith(gone)]
            mics["known"]&=here
        if states.get("stream") is not None:
            if there is None or states["rolling"].idle_expired(now):return      # listening() ends that
            if not is_there(there):change_microphone(SWITCHING)
            elif "renew" in states and "handoff" not in states and quiet() and right_one(there,now):change_microphone("",True)
            elif mics["standin"] and not talking() and any(like(name,mics["standin"]) for name in here-mics["known"]):change_microphone("")
        elif states["phase"] not in ("ready","review") or states.get("busy"):pass
        elif other:look_for_microphones()
        elif waits and now>waits["until"]:
            states.pop("awaiting")
            if status.get().endswith(CONNECT):status.set(status.get()[:-len(CONNECT)]+GO_ON)
        elif waits and mics["listed"]!=waits["listed"] and now>=waits["due"]:
            waits["due"]=now+3
            devices=ready["val"][-1]
            places=order({name for _,name,_ in devices}-waits["known"],True)(devices)
            if not places:return
            # A dead one may stay in the list for a while. The others get their turn.
            place=min(places,key=lambda one:waits["failed"].count(devices[one][1]))
            box.current(place)
            states["idle"]=None
            # Without a text it begins as it always does, in the field of a chat.
            if not waits["explicit"] and states["phase"]=="ready":
                states.pop("awaiting")
                if status.get().endswith(CONNECT):status.set(READY)
            elif (waits["explicit"] or states["by_itself"]) and start(auto=True):
                states["explicit"]=waits["explicit"]
                warn(f"「{called(mics['real'])}」で聞き取りを続けます。")
            elif not states.get("looking"):         # else the list was old, and it was not tried
                waits["failed"].append(devices[place][1])
                waits["due"]=time.monotonic()+max(3,3*(time.monotonic()-now))       # the window stands still while one is opened

    def start(auto=False,again=False):
        """Open the microphone. The recording belongs to no field. again: the microphones have just been looked for anew"""
        if states["phase"] not in ("ready","review") or states.get("busy") or states.get("looking") or not states["enabled"] or not ready:
            return False
        if not again and moved():
            look_for_microphones(not auto)
            return False
        idx=box.current()
        if idx<0:
            # A program that has seen no microphone cannot open one. It goes on by itself when there is one, or with the button.
            given_up()
            told=MIC_DENIED if microphone_denied() else NO_DEVICE
            # The request to look at the last paste is read first, as below.
            if auto and "again" not in states and states.get("unread")==status.get()!=states.get("done"):states.pop("unread")
            elif not auto or status.get()!=told and "awaiting" not in states and not warning():status.set(told)
            return False
        devices=ready["val"][-1]
        # While one only helps out: the right one first, it may work again. If not, the helper once more.
        places=[*dict.fromkeys((*order(careful=auto)(devices)[:1],idx,*(k for k,one in enumerate(devices) if one[1]==mics["last"])))] if mics["standin"] else [idx]
        # Its beginning tells whose voice it is: more of it is kept when that matters.
        # The comparison of voices needs the silence of the room around a short word.
        gate=RollingVoice(pause(),time.monotonic(),room=voice_in_use() is not None)
        lock=threading.Lock()
        device_clock=[time.monotonic()]
        former,was,asked=mics["last"],mics["real"],states["explicit"]
        stream=None
        for idx in places:
            dev_id,name,rate=devices[idx]
            try:
                stream=open_microphone(dev_id,rate,gate,lock,device_clock)
                break
            except Exception as wrong:e=wrong
        if stream is None:
            given_up()
            if again:states["mic_again"]=True
            text,number=mic_trouble(e,states.get("mic_again",False))
            if not auto:
                wait_for_another(20)
                states["awaiting"]["explicit"]=asked
            last_result.microphone(number)
            # The request to look at the last paste is read first. The next try, 5 s later, tells of the microphone.
            if auto and "again" not in states and states.get("unread")==status.get()!=states.get("done"):states.pop("unread")
            else:status.set(text)
            return False
        states["job"]+=1
        device_clock[0]=time.monotonic()        # to open a wireless one can take seconds
        for key in ("mic_bad","mic_again","awaiting","words_on","renew"):states.pop(key,None)
        last_result.hears()
        box.current(idx)
        used(idx)
        states.update(stream=stream,rolling=gate,audio_lock=lock,rate=rate,device_clock=device_clock,phase="listen",
                      listen_due=0.0,draft_due=0.0,fault=False,manual=False,silent_end=False,meant=False,away=None,entered=False,worded=None,assembly=PhraseAssembly())
        panel=states.get("preview")
        if panel is not None:
            # More will be said after a text that may be in the field already.
            if states.get("pasted") and states.get("open",UNSURE).startswith(UNSURE):states["open"]=UNSURE_MORE
            panel["state_line"].set(states.get("open") or GONE_ON+"話した文を末尾に足します。")
        # The request to look at the last paste stays for the start that follows it by itself.
        kept=auto and states.get("unread")==status.get()
        gone=status.get()==states.get("gone",(None,))[0]
        if not kept or gone:
            # Not the one of the last time, and the user has not chosen it.
            if was and was!=mics["real"] and (was!=USUAL or former!=name):warn(("本文を消しました。" if gone else "")+f"「{called(mics['real'])}」で聞き取っています。")
            elif not kept:status.set(mic_text())
        return True

    def watch(now):
        """Remember the field with the text cursor. The own window in front changes nothing."""
        spot,why=windows.look()
        place=spot or windows.unseen()
        if windows.mine(place.top):why="打聞の画面"
        # The task bar and a window that is just changing are passed on the way. They are no place.
        if why not in ("打聞の画面","前面のウィンドウなし","Windowsの画面","切り替え中","読み取り不可"):
            if spot is not None:states["spot"],states["blind"]=spot,None
            elif why==UNSEEN:states["blind"]=place
            # Any other window that tells what it has in front takes the place of a silent one,
            # but not while the screen asks whether to paste into the silent one.
            silent=states["blind"]
            asking=states.get("preview") is not None and NO_FIELD in states.get("open","")
            if silent is not None and place.top!=silent.top and not asking:
                if spot is None and why!=UNSEEN and place.process!="explorer.exe":states["blind"]=None
            if not states["trail"] or states["trail"][-1][1]!=place:states["trail"].append((now,place))
        states["here"]=spot
        states["in_front"]=why=="打聞の画面"
        if not states["in_front"]:view["works"]=False
        if states["spot"] is not None and not windows.alive(states["spot"]):states["spot"]=None
        if states["blind"] is not None and not windows.alive(states["blind"]):states["blind"]=None
        goal=states["blind"] or states["spot"]
        # It has changed some time after the look before this one.
        if not states["goals"] or states["goals"][-1][1]!=goal:states["goals"].append((min(states.get("looked",now),now-0.25),goal))
        states["looked"]=now

    def goal_at(moment):
        """The place that the button named at a moment."""
        return next((spot for since,spot in reversed(states["goals"]) if since<=moment),None)

    def field_at(moment):
        """The field that had the cursor at a moment, or its window when that told no field."""
        found=None
        for seen,spot in states["trail"]:
            if moment is not None and seen>moment+0.25:break
            found=spot
        return found

    def warn(message):
        """The user should see this. For 6 s neither the words in the strip nor a success may cover it."""
        states.update(warning=message,warned=time.monotonic()+6)
        states.pop("ticked",None)
        status.set(message)

    def warning():
        """Such a message is on the screen, and the 6 s are not over."""
        return status.get()==states.get("warning") and time.monotonic()<max(view["until"],states.get("warned",0.0))

    def trouble(message):
        """Something said is missing. The next recording begins by itself and may not cover it at once."""
        states["unread"]=states["amber"]=message
        warn(message)

    def talking():
        """The next sentence has begun, or waits for the model. Its own end opens the window."""
        gate=states.get("rolling")
        return states["phase"]=="listen" and gate is not None and (gate.gate.started and not gate.wordless or bool(gate.completed))

    def asks():
        """A press has not entered the text, and the recording goes on. The reason is told and the body is on the screen, also while the next sentence is being said.
        The next press is for this text, and not for what has been said since then."""
        panel=states["preview"]
        tell(panel["state_line"].get())
        if states["phase"]!="listen":return open_body()
        if panel["text"]().strip():states["confirm"]=panel["text"]()
        panel["show"]()

    def open_body():
        """Show the text that waits: now, or when the sentence that is being said has ended."""
        view["manual"]=False
        if not talking():states["preview"]["show"]()

    def tell(reason):
        """Why a text still waits: above the body, and for 6 s in the strip, although more is being said."""
        states["preview"]["state_line"].set(reason)
        states.pop("ticked",None)
        # Without a recording the body is on the screen. A status that tells of a failure stays then.
        if states["phase"]=="listen" or status.get() in (DRAINING,MIC_OFF,CLOSING,states.pop("done",None)):
            status.set(reason)
            states["warned"]=time.monotonic()+6

    def about_former():
        """What was said about the text before must not stand above this one, which has not gone in."""
        told=status.get()
        if states.pop("former",None)!=told:return
        if states.get("unread")==told:states["unread"]="前の文は、"+told
        status.set("前の文は、"+told)

    def phrase(text,started=None,ok=False):
        """A finished phrase: into the body, or on its way to the cursor when no OK is wanted. ok: that was said after it"""
        panel=states.get("preview")
        if states["direct"] and (panel is None or panel["untouched"]()):
            states["said"].append((text,field_at(started)))
        else:
            preview()["append"](text,started)
            if status.get() in (states.pop("done",None),NO_BODY,NOTHING_THERE,UP_TO_HERE):
                status.set("聞き取り中。" if states["phase"]=="listen" else STOPPED+GO_ON)
            about_former()
            # The sentence is complete and has moved to the body: time to look at it.
            if not ok:open_body()
            line=states["preview"]["state_line"]
            if states.get("open"):line.set(states["open"])
            elif states["direct"]:line.set(BOX_FIRST)

    def keep_said(reason):
        """Phrases that found no field go to the body. Nothing said is lost."""
        texts=[text for text,_ in states["said"]]
        states["said"].clear()
        states.pop("said_until",None)
        panel=preview()
        for text in texts:panel["append"](text)
        if reason==UNSEEN:
            # This message is the question. The next press of OK answers it, for this window only.
            states["blind_ok"]=windows.unseen()
            states["open"]=ask_blind(states["blind_ok"].label).replace("もう一度","")
        elif reason==COPY_LOST:states["open"]=advice(reason)
        about_former()
        tell(states.get("open") or advice(reason))
        open_body()
        if states["phase"]=="ready":states["phase"]="review"

    def send_said(now):
        """Without an OK: the oldest phrases of one field, only while the cursor is still there."""
        if (not states["said"] or "handoff" in states or states["phase"] not in ("ready","listen","draining","review")
                or (states.get("paste") is not None and states["paste"].ticket is not None)):
            return
        origin=states["said"][0][1]
        here,why=windows.look()
        if here is None:
            moved=why
        elif origin is None or here==origin:
            moved=""
        else:
            # An editor that was rebuilt in its own window is still the same place for the user.
            moved="カーソルが移動" if (here.top!=origin.top or windows.usable(origin) or not origin.blind and
                                 (here.chat,here.kind,here.proxy)!=(origin.chat,origin.kind,origin.proxy)) else ""
        if moved:
            if now>states.setdefault("said_until",now+0.8):keep_said(moved)
            return
        states.pop("said_until",None)
        batch=[]
        while states["said"] and states["said"][0][1]==origin:batch.append(states["said"].pop(0)[0])
        text=batch[0]
        for more in batch[1:]:text+=joined(text,more)
        seen=windows.before(here,1)
        last_result.accept("直接入力")
        states["handoff"]=(Handoff(joined(seen[0] if seen else "",text),here,now,stay=True),True)

    def resume():
        """The recording went on during the paste after a spoken OK."""
        if states.get("rolling") is not None:
            states["phase"]="listen"
            with states["audio_lock"]:states["rolling"].anew(time.monotonic())
            if states["rolling"].closed and not states["rolling"].fault:finish()

    def arrived_late(now):
        """A busy application took the text after the check had given up."""
        tx=states["late"]
        if states["paste"].ticket is None:
            states.pop("late")
            return
        if "handoff" in states or now<tx.next:return
        tx.next=now+0.25
        try:
            if not tx.arrived(windows):return
        except Exception:
            return
        states.pop("late")
        if tx in states.get("unsure",()):states["unsure"].remove(tx)
        states["paste"].settle()
        tx.result,tx.reason="入力済",""
        last_result.show(tx)
        told=not warning()
        message=states["done"]=f"{tx.spot.label} に遅れて入りました。まだ送信していません。"
        panel=states.get("preview")
        if panel is not None and states.get("pasted"):
            if (panel["text"]().strip()==tx.text.strip() and not panel["held"]() and states["phase"] in ("listen","review")
                    and not states.get("confirming")):
                states.pop("preview")["dismiss"]()
                if states["phase"]=="review":
                    free()
                    if told:states["unread"]=message
            else:
                message+="本文に同じ文が残っていれば、消してから「入れる」を押してください。"
                states["open"]=message
                panel["state_line"].set(message)
        if told:status.set(message)

    def look_there(tx):
        message=f"{tx.spot.label} に貼り付けました。入ったか見てください。入っていなければ、設定の「以前の本文」からコピーできます。"
        if tx.spot.proxy:message+="選択していた文字が置き換わったときは、Ctrl+Zで戻せます。"
        return message

    def own_body(told=""):
        """The user has been asked whether the text of the last click is in the field, and goes on speaking. As after a key: the next text gets a body of its own.
        told: 消す has answered the question"""
        if "handoff" in states:return False
        tx,panel=states.pop("asked_for",None),states.get("preview")
        if tx is None or panel is None or not states.get("pasted"):return False
        text,queued=panel["text"]().strip(),states.get("queued_ok")
        if states.get("confirming") or panel["held"]() or text!=tx.text.strip() or queued is not None and queued[0].strip()==text:
            # The next sentence comes behind this text. The question speaks of a part of it now, or of nothing that is still there.
            if not states.get("open",UNSURE).startswith(UNSURE):pass
            elif panel["marked"]() or tx.text.strip() in text:states["open"]=UNSURE_MORE
            else:
                for key in ("open","pasted"):states.pop(key,None)
                panel["state_line"].set(FRESH)
            return False
        states.pop("preview")["dismiss"]()
        for key in ("open","pasted","confirm","kept_for"):states.pop(key,None)
        if told:
            states.update(unread=told,gone=(told,time.monotonic()+4))
            states.pop("late",None)         # the next text need not wait for this one
            # As after 消す without a next sentence: it goes on listening there.
            goal=states["blind"] or states["spot"]
            if goal is not None and not goal.chat:states["entered"]=True
        else:
            # It is among the earlier texts already.
            told=states["former"]=states["unread"]=look_there(tx)
            states["warned"]=time.monotonic()+6
            states.setdefault("unsure",[]).append(tx)
        status.set(told)
        return True

    def handed(tx,direct):
        """One text has arrived, or did not."""
        nonlocal last_approved
        states.pop("handoff")
        last_result.show(tx)
        text=tx.text
        if tx.sent is not None:states["keyed"]=tx.sent
        if tx.result=="不一致":states["late"]=tx
        if tx.result!="中止":
            last_approved=text
            if not direct:states.pop("asked_for",None)
        if tx.result=="中止" and tx.reason==COPY_LOST:states["overwrite"]=stamp()
        # Whoever goes on speaking does not look at this window. The next sentences get a body of their own.
        # Whoever has clicked does look at it, and is asked, unless the next sentence has begun.
        speaking=direct or states.get("rolling") is not None
        if speaking and not direct and states.get("by")=="click" and tx.result=="不一致":
            with states["audio_lock"]:speaking=states["rolling"].goes_on()
            if not speaking:states["asked_for"]=tx
        if direct:
            if tx.result=="中止":
                states["said"].insert(0,(text.strip(),tx.spot))
                keep_said(tx.reason)
                return
        elif tx.result=="中止" or tx.result=="不一致" and not speaking:
            states["phase"]="review"
            if tx.result=="中止":
                message=states["preview"]["waits"](advice(tx.reason))
            else:
                unchecked.append(text)
                states["pasted"]=text
                states["preview"]["mark"]()
                message=UNSURE+"入っていれば「消す」、入っていなければもう一度「入れる」を押してください。"
            if tx.result=="不一致" or tx.reason==COPY_LOST:states["open"]=message
            resume()
            states["preview"]["restore"]()
            # Whatever was told on the way to the field is over.
            states["done"]=status.get()
            if states.get("by")=="voice":
                tell(message)
                open_body()
            else:
                states["preview"]["state_line"].set(message)
                asks()
            return
        else:
            states.pop("preview")["dismiss"]()
            free()
            resume()
            if states.get("rolling") is not None:states["renew"]=True
        # Dictation goes on in a place where listening does not start by itself.
        if not tx.spot.chat:states["entered"]=True
        if tx.result=="入力済":
            if unchecked and unchecked[-1]==text:unchecked[-1]=Seen(text)
            message=f"{tx.spot.label} に入れました。まだ送信していません。"
        else:
            # Phrases into one field stay together: the list keeps the last few texts only.
            if speaking and unchecked and states.get("kept_for")==(tx.spot,unchecked[-1]):unchecked[-1]=Seen(unchecked[-1]+"\n"+text)
            else:unchecked.append(Seen(text))
            message=look_there(tx)
            if tx.result=="不一致":
                states["warned"]=time.monotonic()+6
                states.setdefault("unsure",[]).append(tx)
            states["former"]=message
        states["kept_for"]=(tx.spot,unchecked[-1]) if speaking and tx.result!="入力済" else None
        # That this text went in may not cover what the user should see.
        if tx.result!="不一致" and warning():return
        if tx.result=="入力済":states.update(done=message,ticked=time.monotonic()+2)
        states["unread"]=message
        status.set(message)

    def quiet():
        """Nothing is being said, and all that was said stands in the body."""
        gate,parts=states.get("rolling"),states.get("assembly")
        return (states["phase"]=="listen" and "parted" not in states and gate is not None and not (gate.closed or gate.fault or gate.gate.started or gate.completed)
                and not (states.get("busy") or states.get("fault") or "change" in states) and not (parts is not None and parts.fragments))

    def nothing_else():
        """Is there room to say that a key has nothing to do? Not for somebody whose microphone is off, and not over what has become of the last text."""
        return states["phase"]=="listen" and not (warning() or time.monotonic()<states.get("ticked",0) or states.get("former")==status.get())
    def by_key(action,at,over):
        """A shortcut was pressed. at, over: when, and which window was in front. The program may have been busy since then."""
        if action=="listen":return mic_click(returning=False)
        if action=="stop":
            # A registration has the microphone, or will have it, also while listening is turned off.
            if states["enabled"] or states["phase"] in ("enrolling","embedding") or states.get("focus_after_drain") or states.get("asked"):mic_stop()
            return
        # A question in a window of its own comes first. And who presses twice means it once.
        if states.get("confirming") or states.get("asking") or at<states.get(action+"_due",0.0):return
        states[action+"_due"]=at+0.6
        # 消す takes back an 入れる that still waits for the last words.
        if "handoff" in states or action=="enter" and "queued_ok" in states or states["phase"] in ("loading","error","delivery"):return
        panel=states.get("preview")
        if action=="clear":
            if panel is not None and (panel["has_body"]() or panel["drafted"]()):cancel()
            elif nothing_else():status.set(NOTHING_THERE)
            return
        if states["phase"] in ("enrolling","embedding"):return status.set("録音が終わってから、もう一度押してください。")
        if panel is None or not panel["has_body"]():
            if states["direct"] or not unfinished():
                if nothing_else() and not unfinished():status.set("OKなしで入れる設定です。" if states["direct"] else NO_BODY)
                return
            panel=preview()         # the first sentence is on its way
        # Only words are a next sentence. After a noise the key is for the text on the screen.
        if "asked_for" in states and (talking() or states.get("busy")=="clip") and panel["drafted"]() and own_body():
            states["beside"]=status.get()
            panel=preview()
        seen,line=review_slot.winfo_manager() and ui.state()!="iconic",panel["state_line"].get()
        # What has just come has not been read. A question has three sentences: the second press of somebody who has seen nothing happen is no answer to it.
        if (seen or "confirm" in states) and line and not routine(line) and at-max(view["changed"] if seen else 0.0,view["told"])<(2.5 if states.get("open") and states["open"] in line else 0.6):return
        if states.get("grown",0.0)>at and states["phase"]=="listen" and panel["has_body"]() and not states.get("open") and not states.get("pasted"):
            # The key was for the text without this sentence, which has come since then.
            panel["state_line"].set(ADDED)
            return asks()
        panel["ok"](line if seen else "",(states["blind"] or states["spot"]) if windows.mine(over) else Over(over))
        if "handoff" not in states and "queued_ok" not in states:
            # Refused: the reason stands above the body.
            asks()

    control=queue.Queue()
    exiting=threading.Event()
    def listening(now):
        """Upkeep of a running recording, about four times a second."""
        if "change" in states:return        # it is without a microphone for a moment
        gate=states["rolling"]
        with states["audio_lock"]:over,silent=gate.idle_expired(now),not gate.closed and now-states["device_clock"][0]>2.0
        # Over: a long silence ends it, also when the computer has slept. No microphone is opened then.
        if (silent or gate.fault) and not over:
            gone=not is_there(glance())
            if silent and not gone:mics["silent"]=[*mics["silent"][-9:],(mics["real"] or mics["last"],now)]
            # Once it is opened anew. If that does not help, another one is taken.
            if silent or gone:return change_microphone(SWITCHING if gone else "")
        with states["audio_lock"]:
            has_speech=gate.gate.started or bool(gate.completed)
            last_voice=gate.last_voice
            silent=gate.idle_expired(now)
            timeout=silent or gate.total_expired(now)
            fault=gate.fault
        panel=states.get("preview")
        if fault or timeout:
            # It may be the end of this microphone. Windows tells that some seconds later.
            if fault and not over:
                wait_for_another(20)
                states["awaiting"]["listed"]=mics["there"] or mics["listed"]        # what has come before this is no news
            states.update(explicit=False,idle=states["spot"],silent_end=bool(timeout),meant=states["explicit"] and not timeout)
            states["fault"]=bool(fault)
            finish()
            warn((fault or ("しばらく声がなかった" if silent else "1時間続いた")+"ため、聞き取りを止めました。"+
                  ("本文は残っています。" if panel is not None and panel["has_body"]() else ""))+GO_ON)
            return
        here=states["here"]
        if states["in_front"] or (here is not None and (here.chat or states["explicit"])):
            states["away"]=None
        elif states["away"] is None:
            states["away"]=now
        elif (not states["explicit"] and now-states["away"]>2.0 and not has_speech and not states.get("busy")
              and "handoff" not in states and not states["said"]
              and ((panel is None or panel["untouched"]()) and not states["entered"] or now-last_voice>=20.0)):
            # It began by itself in a chat field, and the user has gone elsewhere without a word.
            states["silent_end"]=True
            finish()
            if panel is not None and panel["has_body"]():warn("しばらく声がなかったため、聞き取りを止めました。本文は残っています。"+GO_ON)
            return
        # Of whom the sound is turns out later, when only one voice is to be heard.
        if has_speech and panel is None and not states["direct"] and not states["focus_on"]:
            preview()

    def drained():
        """Every word of a stopped recording is text now."""
        gate=states.pop("rolling",None);states.pop("audio_lock",None)
        if gate is not None and gate.fault:states["fault"]=True
        tail=states.get("assembly")
        final=tail.flush() if tail is not None else None
        if final:phrase(*final)
        panel=states.get("preview")
        if status.get()==DRAINING:status.set(STOPPED+GO_ON)
        for key in ("parted","beside"):states.pop(key,None)
        if panel is not None and panel["has_body"]():
            states["phase"]="review"
            panel["draft"]("")
            if states.get("fault"):
                panel["state_line"].set(states.get("open") or "音声の一部が抜けました。本文を確認して、「入れる」を押してください。")
            elif not states.get("manual"):
                panel["state_line"].set(states.get("open") or CHECK)
            panel["settled"]()
            if "handoff" not in states:panel["show"]()
        else:
            if states.pop("queued_ok",None) is not None:last_result.refused("本文なし")
            if panel is not None:
                states.pop("preview",None)
                panel["dismiss"]()
            states["phase"]="ready"

    def tick():
        now=time.monotonic()
        paste=states.get("paste")
        if paste is not None:paste.restore(now)
        while True:
            try: event=control.get_nowait()
            except queue.Empty: break
            (by_key if event[0]=="key" else keys_there)(*event[1:])
        if news and states["phase"] in ("ready","listen") and not states.get("mic_bad"):
            if "told" in states and status.get()==news[0]:
                if now>=states["told"]:
                    news.popleft()
                    states.pop("told")
            elif not warning():
                # Listening begins by itself and may not cover it at once. What a press has covered comes again.
                states.update(unread=news[0],told=now+6)
                warn(news[0])
        if states["phase"]=="enrolling":enrollment_recorded(now)
        done=states.get("short_done")
        if done is not None:
            # Long enough to read it and to take it back. While the body is open nobody sees it.
            if not question.winfo_manager():done["until"]=None
            elif done["until"] is None:done["until"]=now+SHORT_DONE_STAYS
            elif now>=done["until"]:
                states.pop("short_done")
                arrange()
        if "late" in states:arrived_late(now)
        # While the program itself moves between the windows there is nothing to learn from them.
        if now>=states["look_due"] and ("handoff" not in states or states["handoff"][0].attempted):
            watch(now)
            # A slow application must not slow this window down.
            done=time.monotonic()
            states["look_due"]=done+max(0.2,min(0.4,4*(done-now)))
        follow_microphones(now)
        if now>=states.get("again",now+1) and not states.get("busy"):
            if states["phase"]!="ready" or not states["enabled"]:states.pop("again")
            elif not states.get("looking"):
                meant=states.get("meant",False)
                # As when it begins by itself: only the button takes a headset with music in place of the microphone in use.
                safe=order(careful=True)(ready["val"][-1])
                if mics["last"] and safe and box.current() not in safe:box.current(safe[0])
                if mics["last"] and box.current()>=0 and box.current() not in safe and not moved():
                    states.pop("again")
                    status.set(MIC_LOST+GO_ON)
                elif start(auto=True):
                    states.pop("again")
                    if meant:states["explicit"]=True
                    # It was listening there already. That does not end after two seconds.
                    goal=states["blind"] or states["spot"]
                    if goal is not None and not goal.chat:states["entered"]=True
                elif states.get("mic_bad"):states.pop("again")
        if now>=states.get("gone",(None,now+1))[1] and not ("again" in states and (states.get("busy") or states.get("looking"))):
            told=states.pop("gone")[0]
            if states.get("unread")==told:states.pop("unread")
            # The sound of Windows has not answered until now: nothing begins long after 消す.
            if states["phase"]=="ready":states.pop("again",None)
            if status.get()==told and states["phase"] in ("ready","listen"):
                # The message about the missing microphone goes when there is one.
                if states["phase"]=="ready" and states["enabled"] and box.current()<0:states["mic_bad"]=True
                status.set(mic_text() if states["phase"]=="listen" else MIC_OFF if not states["enabled"] else (MIC_DENIED if microphone_denied() else NO_DEVICE) if box.current()<0 else
                           mic_trouble("",bool(states.get("mic_again")))[0] if states.get("mic_bad") else READY)
        if states["phase"]=="listen" and now>states["listen_due"]:
            states["listen_due"]=now+0.25
            listening(now)
        gate=states.get("rolling")
        if states.get("parted")==0 and states["phase"]=="listen" and not states.get("busy"):so_far()
        if gate is not None and states["phase"] in ("listen","draining") and not states.get("busy"):
            with states["audio_lock"]:
                clip=gate.completed.popleft() if gate.completed else None
            if clip:
                states.update(busy="clip",writing=clip)
                if "parted" in states:states["parted"]=max(0,states["parted"]-1)
                work.put((decode,(clip,states["rate"],states["job"],None,voice_in_use())))
            elif states["phase"]=="listen" and now>=states["draft_due"]:
                with states["audio_lock"]: piece=gate.draft()
                if piece:
                    serial,snapshot=piece
                    # Only a video goes on: the computer need not look all the time.
                    states["draft_due"]=now+(WORDLESS_STEP if gate.wordless else DRAFT_STEP)
                    states["busy"]=True
                    work.put((decode,(snapshot,states["rate"],states["job"],serial,voice_in_use())))
            elif states["phase"]=="draining":
                drained()
        if states["phase"] in ("ready","review") and not states.get("busy"):
            # The switch comes first. It must neither undo the registration nor cover what that says.
            if states.pop("focus_toggle_after_drain",False) and states.get("focus_profile") is not None:set_focus()
            what=states.pop("focus_after_drain",None)
            if what:hear_signal() if what=="words" else enrollment_click()
        here=states["here"]
        if states["idle"] is not None and here!=states["idle"]:states["idle"]=None
        if ((states["phase"]=="ready" or goes_on()) and states["enabled"] and not states.get("busy") and now>=states["auto_due"]
                and states["idle"] is None and (here is not None and (here.chat and states["by_itself"] or states["explicit"] or goes_on() and here.top==states["words_on"]) or
                here is None and states["explicit"] and states["blind"] is not None and windows.front()==states["blind"].top)):
            states["auto_due"]=now+0.25
            # Once one has been in use, only the button takes a headset with music in its place.
            safe=order(careful=True)(ready["val"][-1])
            if "awaiting" not in states and mics["last"] and safe and box.current() not in safe:box.current(safe[0])
            if "awaiting" not in states and (not mics["last"] or box.current()<0) or box.current() in safe:start(auto=True)
            elif "awaiting" not in states and status.get() in (READY,STOPPED+GO_ON,states.get("done")):status.set(MIC_LOST+GO_ON)
        while True:
            try: kind,data,job=results.get_nowait()
            except queue.Empty: break
            if job is not None: states.update(busy=False,writing=None)
            if job is not None and job!=states["job"]: continue
            if kind=="words":
                token,value=data
                if states["phase"]!="embedding" or token is not states.get("focus_token"):continue
                enrolled()
                words_heard(value)
            elif kind in ("focus_profile","focus_error"):
                token,value=data
                # It was given up in the meantime.
                if states["phase"]!="embedding" or token is not states.get("focus_token"):continue
                enrolled()
                if kind=="focus_profile":
                    states.update(focus_profile=value,focus_on=True)
                    status.set("声を登録しました。自分の声を優先します。")
                else:trouble("声を登録できませんでした。"+value)
            elif kind=="ready":
                ready["val"]=data
                found=show_microphones(data[-1])
                threading.Thread(target=look_around,daemon=True).start()
                states["phase"]="ready"
                if box.current()<0:
                    states["mic_bad"]=True
                    status.set(MIC_DENIED if microphone_denied() else NO_DEVICE)
                else:
                    status.set(READY if states["enabled"] else MIC_OFF)
                    if not found:news.append(OTHER_MIC)
                dictionary_changed()
                ask_about_names()
            elif kind=="microphones":renewed(data)
            elif kind=="changed":changed(*data)
            elif kind=="error":
                states["phase"]="ready" if ready else "error"
                last_result.failed("準備できませんでした　"+data[1])
                status.set(data[0])
            elif kind=="chunk":
                txt,accepted,clip=data
                states["hearing"]=txt
                if txt and not clip.alone:own_body()
                if txt:
                    last_result.words(glossary.current,glossary.trouble)
                    trouble_now=glossary.trouble or glossary.current.trouble
                    before=states.get("dictionary_trouble")
                    if trouble_now and trouble_now!=before:trouble(trouble_now)
                    elif before and not trouble_now:        # This sentence was converted again.
                        if states.get("unread")==before:states.pop("unread")
                        if status.get()==before:status.set(mic_text() if states["phase"]=="listen" else STOPPED+GO_ON)
                    states["dictionary_trouble"]=trouble_now
                panel=states.get("preview")
                pieces=states["assembly"].fragments
                if clip.alone and (accepted and not ended(pieces[-1]) or signal_rests(pieces[-1],clip.alone) if pieces else panel is not None and signal_rests(panel["text"](),clip.alone)):
                    # 合図の言葉は、| OK、入れていいよ。 Only the forced cut has made a sentence of these words.
                    txt,accepted=SpokenPhrase(clip.alone,False),False
                if accepted:
                    # Half of the OK may stand there as a provisional result.
                    if panel is not None:panel["draft"]("")
                    # What was said in the same breath comes first.
                    final=states["assembly"].append(txt,clip)
                    if final:
                        phrase(*final,ok=True)
                        panel=states.get("preview")
                    # An OK without a text changes nothing: listening goes on.
                    if panel is not None and panel["has_body"]() and states["phase"] in ("listen","draining","review"):
                        # Same callback as the button: only the body on the screen is approved.
                        panel["deliver"](clip)
                        # Refused: the reason is written above the body.
                        if "handoff" not in states:
                            if states["phase"]=="listen":tell(panel["state_line"].get())
                            open_body()
                    elif not final and (states["phase"]!="listen" or nothing_else()):
                        status.set("OKなしで入れる設定です。" if states["direct"] else NO_BODY)
                    states.pop("hearing")
                    continue
                assembly=states["assembly"]
                final=assembly.append(txt,clip)
                if final:phrase(*final)
                shown=assembly.preview() if assembly.fragments else ""
                panel=states.get("preview")
                if panel is not None:
                    panel["draft"](shown)
                    # A noise without words has hidden the body for nothing.
                    if not final and not shown and not view["manual"] and not talking() and panel["has_body"]():panel["show"]()
                elif shown and not states["direct"]:preview()["draft"](shown)
                # What was heard turned out to be no words.
                elif not final and not shown and states["phase"]=="listen" and status.get().startswith(HEARD):status.set(mic_text())
                if accepted is None and panel is not None and panel["has_body"]():
                    # What still stands comes first: that a text may be in the field already, for one.
                    learns=voice_in_use() is not None and doubted(voice_in_use())
                    states["refused_ok"]=panel["text"]() if learns else None
                    told=states.get("open") or (SAY_AGAIN if learns else OTHER_VOICE)
                    panel["state_line"].set(told)
                    if states["phase"]=="listen":tell(told)
                    open_body()
                states.pop("hearing")
            elif kind=="draft":
                serial,txt=data
                g=states.get("rolling")
                if states["phase"]!="listen" or g is None: continue
                with states["audio_lock"]:
                    recent=serial==g.serial
                    # The whole sentence is on its way then. What stands there stays until it comes.
                    if g.heard(serial,txt.quiet,txt.sure):continue
                if not recent: continue
                # A few words beside a video, too short to compare: a later look tells whose they are. The body need not blink for them.
                if txt and g.beside and not txt.sure: continue
                txt=states["assembly"].preview(txt)
                panel=states.get("preview")
                if panel is not None:
                    panel["draft"](txt)
                    # Two seconds of sound without a word are a noise. The text need not wait for its end.
                    if txt:states["worded"]=serial
                    # Or they were the words of a video, and it goes on.
                    elif (len(g.gate.blocks)-g.gate.ahead>=2*BLOCKS_PER_SECOND and (states["worded"]!=serial or g.wordless)
                          and not view["manual"] and panel["has_body"]()):panel["show"]()
                elif txt and states["direct"]:
                    # The warning about the sentence before stays long enough to be read.
                    if status.get()!=states.get("unread") or time.monotonic()>=view["until"]:
                        status.set(HEARD+txt)
                elif txt:preview()["draft"](txt)
                elif g.wordless and status.get().startswith(HEARD):status.set(mic_text())
            elif kind=="chunk_error":
                states["fault"]=True
                finish()
                last_result.failed("音声の一部を文字にできませんでした　"+data)
                panel=states.get("preview")
                trouble("音声の一部を文字にできませんでした。"+(STOPPED+GO_ON if panel is not None and panel["has_body"]() else ""))
            # A provisional decode never stops capture or replaces committed text.
        send_said(time.monotonic())
        if "handoff" in states:
            tx,direct=states["handoff"]
            if states.get("paste") is None:
                try:
                    states["paste"]=Paste.for_windows(review_hwnd,windows)
                except Exception:
                    tx.stop("クリップボードを使用できない")
            if tx.step(windows,states.get("paste"),time.monotonic()) is not None:handed(tx,direct)
        render_mic()
        render_focus()
        if signals is not None and signals.top.winfo_exists():signals.listening(asks_words())
        some=bool(last_approved or unchecked or rescued)
        if some==history_button.instate(["disabled"]):history_button.state(["!disabled" if some else "disabled"])
        show_words()
    def from_before(texts):
        """The last run has left these. Is there one that the user has not seen?"""
        if all(isinstance(text,Seen) for text in texts):return
        states["rescued"]=True
        news.append(RESCUED)
    def keep_waiting():
        """Every two seconds, the text for the next start in case this one ends suddenly."""
        now=time.monotonic()
        if now>=states["rescue_due"]:
            states["rescue_due"]=now+2
            late=rescue.keep(waiting_texts())
            if late:
                # Until now another program has held the file of the last run.
                rescued[:0]=late[-40:]
                from_before(late)
    def beat():
        """tick, for ever: a failure in it must not stop the window, the microphone button and the copy of the text."""
        try:
            for step in (tick,keep_waiting):
                try:step()
                except Exception as exc:
                    # The sentence that it was busy with may be nowhere yet.
                    lost=states.pop("hearing","")
                    if lost:unchecked.append(lost)
                    ui.report_callback_exception(type(exc),exc,exc.__traceback__)
        finally:
            if not exiting.is_set():ui.after(25,beat)
    def unfinished():
        """Something was said that is in no field yet."""
        gate,panel,parts=states.get("rolling"),states.get("preview"),states.get("assembly")
        return bool(states["said"] or "handoff" in states or states.get("busy") and states["phase"] in ("listen","draining","review") or
                    gate is not None and (gate.gate.started or gate.completed) or parts is not None and parts.fragments or
                    panel is not None and (panel["has_body"]() or panel["drafted"]()))
    def sure(messagebox,text):
        """Meanwhile no key enters the text behind the question."""
        states["asking"]=True
        try:return messagebox.askyesno("打聞",text,parent=ui)
        finally:states.pop("asking")
    def close():
        paste=states.get("paste")
        going=states.get("handoff") or paste is not None and paste.ticket
        if going:
            # A few seconds. If it takes longer, something is wrong with it, and nobody should need the Task Manager.
            if states.get("closing",(None,))[0]!=going:states["closing"]=going,time.monotonic()+10
            if time.monotonic()<states["closing"][1]:
                status.set(CLOSING)
                return
        ask=[*(["まだ入れていない文があります。"] if unfinished() else []),
             *(["貼り付けた文が入ったか、確認できていません。"] if states.get("unsure") else []),
             *(["前回の文を、まだ見ていません。設定の「以前の本文」にあります。"] if states.get("rescued") else [])]
        if ask:
            ask="\n".join([*ask,"終了すると消えます。終了しますか？"])
            from tkinter import messagebox
            finish()
            if not sure(messagebox,ask):return
        lost=dictionary.unsaved() if dictionary is not None and dictionary.top.winfo_exists() else ""
        if lost:
            from tkinter import messagebox
            if not sure(messagebox,"辞書に、"+lost+"\nこのまま終了しますか？"):
                dictionary.top.lift()
                return
        exiting.set()
        stop_enrollment()
        stop()
        # A delivery that hangs never came to this. After ten seconds nobody waits for the text any more.
        for _ in range(5):
            if paste is None or paste.ticket is None:break
            paste.settle()
            if not paste.restore(time.monotonic()):time.sleep(.1)
        rescue.clear()
        ui.destroy()
    threading.Thread(target=keys.run,args=(exiting,),daemon=True).start()
    work.put((warmup,()))
    threading.Thread(target=worker,daemon=True).start()
    rescued+=rescue.read()[-40:]
    from_before(rescued)
    if get_by_itself(config) is None:ask_first()
    ui.after(25,beat)
    ui.protocol("WM_DELETE_WINDOW",close)
    ui.mainloop()

def check():
    """For install.py: everything is there and can be loaded. Opens neither a window nor a microphone."""
    import tkinter
    tkinter.Tcl()
    import numpy as np
    import sounddevice as sd
    sd.query_hostapis()
    Windows()
    engine=load_engine(ROOT/"engine",model_path())
    noise=[np.random.default_rng(1).normal(0,0.05,(16000*2,1)).astype(np.float32)]
    voice=make_profile(load_voice(ROOT/"engine",voice_path()),noise,16000) if voice_available(ROOT/"engine",voice_path()) else None
    recognize(engine,noise,16000,voice=voice)

def run():
    try:
        check() if "--check" in sys.argv[1:] else main()
    except Exception as exc:
        note_error(data_folder(),VERSION,exc)
        text=why_not_ready(exc)
        if "--check" in sys.argv[1:]:sys.exit(f"（{type(exc).__name__}: {exc}）\n{text}")      # install.py shows the last lines
        tell_user(text)
        sys.exit(1)

if __name__=="__main__":
    run()
