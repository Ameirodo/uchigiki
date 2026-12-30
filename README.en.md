# Uchigiki 打聞

[日本語](README.md) | **English**

**Japanese dictation for Windows. What you say is written into the field that has the text cursor.**

It is an all-in-one AI dictation program. It uses the 4-bit version of the Japanese speech recognition AI Haas-ja v1.5, and the AI model and the parts that run it come in one zip. That makes the download large, about 550 MB, but there is no AI to set up separately and no online AI service to sign up for. The AI runs on the CPU, not on a GPU, so no graphics card is needed.

You speak Japanese, check the text in a small window, press the button, and it goes into ChatGPT, Claude, Notepad or any other field that takes a paste. Speech is turned into text entirely on your own computer. Neither your voice nor your text is sent anywhere.

![The window in which you check the text](docs/body.png)

It recognises **Japanese only**, and its windows are in Japanese. English words inside a Japanese sentence are fine.

- It never sends a message and never presses Enter.
- It does not write into password fields, terminals, the address bar of a browser, read-only fields or programs that run as administrator.
- Names and terms can be registered in a dictionary.
- It can learn your voice in ten seconds and then prefers it to the others in the room.
- There are nine colours to choose from.

![The nine colours](docs/colours.png)

*Uchigiki* (打聞, "oo-chee-ghee-kee") is an old Japanese word for writing down what one has heard, just as it was said.

> An unofficial tool made by an individual. It is not affiliated with or endorsed by Third Intelligence, Studio Yebisu, Palabra.ai, OpenAI, Anthropic, Google, Microsoft, Intel or anyone else named on this page. Product names are trademarks of their owners. Free, with no warranty: please read the [disclaimer](#disclaimer) before you use it.

## Requirements

Windows 11, or Windows 10 version 1809 or later, 64-bit Intel or AMD (no Arm). 8 GB of memory, of which about 1.2 GB are used (about 1.5 GB for a moment at the start), 0.2 GB more when it listens for your voice. 2.1 GB of free disk space during setup, 1 GB afterwards. No graphics card is needed. Tested on Windows 11 only; Windows 10 has not been tried yet.

A recent Microsoft Visual C++ Redistributable (x64) has to be there. Most computers have it. If yours has none or an old one, the setup stops and shows [its address at Microsoft](https://aka.ms/vs/17/release/vc_redist.x64.exe); only then you need a connection and administrator rights.

## Setup

1. If you have no Python yet, install 3.10 or later with the "Windows installer (64-bit)" from [python.org](https://www.python.org/downloads/windows/). Take it from the list of releases on that page, not the "Python install manager" at the top. It is only needed to run the setup.
2. Download `Uchigiki-1.0.0.zip` (about 550 MB) from [Releases](../../releases/latest), right-click it and choose "Extract All". Everything is in it, also the speech model and PyTorch.
3. Open the folder `Uchigiki` in the extracted folder, double-click `install.py` (Windows may show it only as `install`) and press Enter twice (type `y` at the second question for a desktop shortcut). It takes a few minutes and needs no connection. If nothing happens, Python is missing: go back to step 1. With the first Enter you agree to the terms of Microsoft and Intel for their parts, see [Credits and licence](#credits-and-licence).
4. Open 打聞 from the Start menu. You can delete the zip and the extracted folder.

At the first start it asks when to listen. You can change this later with the switch チャットの欄で自動で聞く in the settings. **自動で始める** turns the microphone on as soon as you put the cursor into the message field of ChatGPT, Claude, Codex, Antigravity or Gemini. This means their apps, and the pages of ChatGPT, Claude and Gemini in Chrome and Edge. After you leave the field it goes on listening as long as there is any sound, also music or a video; in a quiet room it stops within about 20 seconds. While a video or music plays it stops by itself only after about an hour: use `Ctrl` + `Alt` + `F9`. If you started it with the microphone button, it goes on in every field and also after a text has been inserted. **ボタンを押した時だけ** listens only after you press the microphone button or `Ctrl` + `Alt` + `F8`, and stops when the text has been inserted, unless you insert it by voice or with `Ctrl` + `Alt` + `F10`, or have turned on 話した文をそのまま入れる (insert without asking). Choose this one if you are often in meetings.

**Right after you click into the field or press the button, your first word may be lost**, because the microphone needs a moment to open: wait until the small window says 聞き取り中 (listening). In both cases listening stops after 75 seconds of silence. To start again, press the microphone button or `Ctrl` + `Alt` + `F8`; with 自動で始める you can also leave the field and come back, unless a text is still waiting.

`Ctrl` + `Alt` + `F9` stops listening. After that it does not start by itself until you press the microphone button or `Ctrl` + `Alt` + `F8`, or open the program again. While Uchigiki is open, other programs do not get its keys. If another program already has one of them, only that one does not work; choose another one, see [Your own words and keys](#your-own-words-and-keys). Muting yourself in a meeting program does not mute Uchigiki.

You can change microphones while Uchigiki is open. If the one in use is unplugged or its battery is empty, listening goes on with another connected microphone and the text stays; a few words may be missing in between. If there is no other one, listening stops, and **it starts again by itself when you connect one within five minutes**, unless you press `Ctrl` + `Alt` + `F9` or close Uchigiki. After that, press the microphone button. If a webcam or the like has taken over, Uchigiki goes back to your microphone, or one of the same make, in a pause of your speech as soon as it is connected. It never moves by itself to a wireless headset of another make, because that lowers the quality of the music you hear: press the microphone button or choose it in the settings to use it. If such a headset is the default microphone of Windows, the music may get worse while Uchigiki listens; choose another microphone in the settings if that disturbs you. Nor does it move to the sound of the computer (Stereo Mix), a line input or a virtual microphone. You can choose those in the settings.

To insert the text, click where it should go and press 入れる or `Ctrl` + `Alt` + `F10`. If text is selected there, nothing is inserted, so that it is not replaced: click once first. (Where the selection cannot be read, as in VS Code, it is replaced; `Ctrl` + `Z` brings it back.) Or say 「OK、入れていいよ」 (OK, ireteiiyo) after your sentence, right behind it or later. The text goes in about 4 seconds after your last word (change this with 話し終えてから待つ時間 in the settings), up to 5 while a video plays, without the words of the OK, and it goes on listening. To discard the text press 消す: if it was listening, it goes on. The last eight such texts stay under 以前の本文 (earlier texts) in the settings until you close the program. If you chose 自動で始める, the microphone stays open when you press 入れる or 消す: you can say the next sentence at once, and it becomes the next text. But if you press in the middle of a sentence and are asked to press again, every sentence that you finish before the second press goes into the same text. If the program says 入ったか確認できません (it cannot tell whether the text went in), look at the field: press 消す if the text is there, or 入れる once more if it is not. 消す removes only that text, even if you are already saying the next sentence. If you want 「OK、入れていいよ」 itself as text at the end of a sentence, type it.

While you speak the window is one low row. At the first start it stands in the middle of the lower edge of the screen, right on the taskbar. It always stays in front of the other windows: if it is in the way, move it or minimise it with the － on the row. The buttons withdraw while you speak and come back when you move the mouse onto the row. Drag it where it has no button: let go near the lower edge and it stands on the taskbar again, near the middle exactly in the middle; let go higher up and it floats there. Wherever you have put it, it goes back to the middle by itself each time the window with the text closes. Turn 自動で真ん中の下に戻る off in the settings to leave it where it is; いま戻す in the same line puts it back at once. The window with the text grows upwards from there; it can be moved on its own, and the row then stays where it is. Just after the window has changed, a press may not count, so that a double click does not insert a text you have not read: press once more.

### Your own words and keys

In the settings, press 変える (change) beside 合図とキー (signals and keys).

- **Words**: type what you want to say instead of 「OK、入れていいよ」 and press 登録 (register), up to five. Or press 話して入れる and say it within four seconds: it is written into the field the way the recogniser hears it. Then press 登録. For words with Latin letters or digits, use this second way. Listening pauses meanwhile and goes on when you are back in your text field. The words count only after a finished sentence. Choose something that you do not usually say there, in everyday words (「確定です」, 「これで入れて」): unusual words are misheard more often. Fillers like 「はい」 and words of fewer than three kana are not accepted. A registered voice stays valid when you change them.
- **Keys**: insert (`Ctrl` + `Alt` + `F10`), start or stop listening (`Ctrl` + `Alt` + `F8`), stop listening (`Ctrl` + `Alt` + `F9`), and discard (none at first). Press the name of the key, then the new one: any key together with two of `Ctrl`, `Alt` and `Shift`, or `F1` to `F11` and a few others alone. `Delete` leaves it without a key. They work while another program is in front. If you press the one for inserting while you are still speaking, your last words are added to the text and listening goes on; read the text and press again to insert it. What you are saying at the second press belongs to the next text, unless you have finished another sentence since the first press: then it is added too, and you are asked once more. When Uchigiki asks something before it inserts the text, read that first: a press that comes at once does not count (up to three seconds). If another window has come to the front since the press, nothing is inserted.

### Your own voice first

If others talk nearby or a TV is on, press 自分の声を登録 (register my voice) in the settings and read aloud, within ten seconds, alone and as usual, the words that appear there: 「今日は音声入力のテストをしています。いい天気ですね。OK、入れていいよ」. Your voice is then preferred, and a spoken OK is checked to be yours; the one at the end of these words is what it is compared with (if you have chosen other words, they stand there). The switch 自分の声を優先する (my own voice first) turns this off again. Do this also if you talk while a video plays: the pause is counted from your own last word, so your sentence is ready although the video goes on. Without it, the words of the video are written too, and nothing is ready until they stop. Music without singing, or a machine, does not hold it up; the words of a song count like those of a video. The voice is kept as numbers in memory, never in a file, and is gone when you close the program, so register again each time. A few of your later OKs that are close to it are remembered in the same way, so that the next ones pass more easily. It is not perfect: a similar voice can get through, also with its OK (more easily if the OK is said again right after it was refused; it only inserts the text and never sends it), other voices in a noisy room can as well, a sentence that somebody says right before or right after yours is written too, and if somebody else is louder than you, your sentence can be lost. A quick or quiet OK, or one beside a loud video, may be refused; then say it again or press 入れる. If that happens often, register again. If it was written down as text, delete it first. It is no way to prove who is speaking.

## What it reads, writes and contacts

The program never uses the network. `Uchigiki-1.0.0.zip` brings the unchanged files of their publishers along in the folder `parts`: Python (python.org), PyTorch (pytorch.org), 7 libraries (PyPI) and the speech model (Hugging Face). The part that tells voices apart (ReDimNet2 by Palabra.ai) is there too: it was taken out of the file of Haas-ja v1.5 and saved in another format, see [NOTICE](NOTICE). Each has a fixed version and is used only if its SHA-256 matches the one written in `install.py`. If one is missing or damaged, `install.py` fetches that one from its publisher. Only the part that tells voices apart cannot be fetched; without it everything else works.

Everything is in one folder, `C:\Users\<name>\Uchigiki`. Outside of it there are only the shortcuts. Your files are in `data`: the settings, the dictionary, a list of errors without any dictated text, and an encrypted copy of text that you have not used, have discarded, or that may not have arrived. This copy is deleted when you close the program; if Windows is shut down or the program ends suddenly, it is offered again at the next start. Audio is never written to disk.

To paste, it uses the clipboard and then restores what was there. If what you have copied cannot be restored, for example a table, nothing is inserted and it tells you so. If you press 入れる again, the text goes in and that copy is lost. It reads the field with the cursor to check that the text arrived, and in Chrome and Edge the address, to know whether the page is a chat. Neither is stored.

## Update and removal

To update, close the program, extract `Uchigiki-(version)-update.zip` of the new version (about 0.6 MB, from [Releases](../../releases/latest)) and run the `install.py` in its folder `Uchigiki`. It keeps the speech model and PyTorch that are there. The dictionary and the settings stay. If files are missing or damaged, run the `install.py` of the large zip once more: it repairs everything without a connection. To remove it, run `install.py`, type `d` and press Enter, then type `1` to keep your dictionary and settings or `2` to delete everything.

## Disclaimer

- This software is free and comes with **no warranty**. Whether you use it is your own decision and at your own risk.
- To the extent the law allows, the author is not liable for any damage caused by using it or by being unable to use it (this does not cover cases in which the law does not let liability be excluded, such as intent or gross negligence). This includes words that were misheard, text that went into the wrong field, text that was lost, and the voices of others that were written down.
- Check the text yourself before you send or use it. It is not suited to uses in which a mistake does great harm, such as medical, legal or financial ones.
- The microphone also hears the people around you. In meetings, in calls and wherever others are present, follow the rules that apply there and ask for consent where it is needed.
- Fixes, answers and further updates are not promised.

The formal terms are those of the [Apache License 2.0](LICENSE).

## Questions and bugs

Please use [Issues](../../issues). Before you attach a picture or copy a message, check that it shows no names and nothing you have dictated. The setup, the settings and security software can show a path such as `C:\Users\<name>`: take that name out, it is your Windows user name. `error.txt` has neither. Do not attach `terms.tsv` or `settings.json`: they hold the words of your dictionary, the name of your microphone and your signal words.

## Acknowledgements

Uchigiki took shape with the help of what these people have shared. Thank you all.

- **Third Intelligence** — for publishing the speech model [Haas-ja v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5), on which all recognition here rests.
- **Studio Yebisu** — for publishing the [4-bit version](https://huggingface.co/StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit) of it, which made it possible to put everything into one zip.
- **Palabra.ai** — for publishing [ReDimNet2](https://github.com/PalabraAI/redimnet2), which lets Uchigiki prefer your own voice.
- **Rio | Kuuki Design (クウキデザイン)** — whose public [video](https://www.youtube.com/watch?v=BGQq1R9LOnM) (also in the free part of this [article](https://note.com/kuukidesign/n/n2d1a9f63ac98)) shows a small window in the middle of the lower edge of the screen. The place of the window of Uchigiki follows that example.

Thanks also to everyone who works on Python, PyTorch, NumPy and the other parts.

## Credits and licence

Speech recognition uses an [unofficial 4-bit version](https://huggingface.co/StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit) by Studio Yebisu of [Haas-ja v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5) by Third Intelligence, both under the Apache License 2.0. Voices are told apart by [ReDimNet2](https://github.com/PalabraAI/redimnet2) by Palabra.ai (MIT License), which is also a part of Haas-ja v1.5. Whether this part may be used commercially is not clear, see [licenses](licenses/README.md). The program was made together with AI.

[Apache License 2.0](LICENSE) for Uchigiki itself. The parts that come with it keep their own licences; those of Microsoft and Intel are free of charge but not open source. By installing the parts or passing them on you agree to the terms of Microsoft and Intel, named in [NOTICE](NOTICE) and [licenses](licenses/README.md).
