# 部品のライセンス / Licences of the parts

打聞そのものは [Apache License 2.0](../LICENSE) です。`Uchigiki-1.0.0.zip` の `parts` フォルダーには、ほかの人が作った次の部品が入っています。声を聞き分ける部品のほかは、配布元のファイルのままです。これらは打聞のライセンスではなく、それぞれのライセンスに従います。

Uchigiki itself is under the Apache License 2.0. The folder `parts` of the large zip holds the following files of other publishers, all but the one that tells voices apart unchanged. Each keeps its own licence. "Inside" means that the text is in the file itself, and after the installation in `python\Lib\site-packages\<name>.dist-info`.

| Part | Licence | Text |
|---|---|---|
| [Haas-ja v1.5 Ternary & 4bit](https://huggingface.co/StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit), by Studio Yebisu, from [Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5) by Third Intelligence | Apache-2.0 | [LICENSE](haas/LICENSE.txt), [NOTICE](haas/NOTICE.txt) |
| `haas-ja-speaker.safetensors`: the weights of [ReDimNet2-B6](https://github.com/PalabraAI/redimnet2) by Palabra.ai, which are also in [Haas-ja-v1.5](https://huggingface.co/third-intelligence/Haas-ja-v1.5) by Third Intelligence. Saved in another format, see [NOTICE](../NOTICE) | MIT (Palabra.ai), Apache-2.0 (Third Intelligence) | [MIT](redimnet2/LICENSE.txt), [Apache-2.0](haas/LICENSE.txt) |
| [Python 3.13.17](https://www.python.org/) | PSF-2.0 and others; Microsoft Distributable Code | Inside: `LICENSE.txt`, `Doc\html\license.html`. Also [HACL*](python/HACL.txt) (MIT) and the font of its manual, [Vazirmatn](python/Vazirmatn-OFL.txt) (OFL-1.1) |
| [PyTorch 2.11.0](https://pytorch.org/) | BSD-3-Clause and others | Inside: `LICENSE`, `NOTICE`. Also [oneDNN](pytorch/oneDNN-third-party-programs.txt), [ittapi](pytorch/ittapi.txt), [libuv](pytorch/libuv.txt), [JSON for Modern C++](pytorch/nlohmann-json.txt), [concurrentqueue](pytorch/concurrentqueue.txt), [Preact](pytorch/preact.txt), [packaging](pytorch/packaging.txt) |
| Intel oneMKL (Copyright (C) 1985 Intel Corporation) and the Intel OpenMP Runtime Library (Copyright (C) 1997-2025, Intel Corporation. All rights reserved.), in PyTorch | Intel Simplified Software License | [oneMKL](intel/oneMKL-license.txt), its third parties ([1](intel/oneMKL-third-party-programs.txt), [2](intel/oneMKL-third-party-programs-safestring.txt)), [OpenMP](intel/OpenMP-license.txt), [its third parties](intel/OpenMP-third-party-programs.txt) |
| [NumPy 2.5.5](https://numpy.org/) | BSD-3-Clause and others; Microsoft runtime | Inside. Also [winpthreads](numpy/winpthreads.txt) and the [MinGW-w64 runtime](numpy/mingw-w64-runtime.txt) in its OpenBLAS |
| [safetensors 0.8.0](https://github.com/huggingface/safetensors) | Apache-2.0 | Inside, with a list of the Rust crates in it (`sboms`). Also [zmij](safetensors/zmij.txt) (MIT) |
| [cffi 2.1.1](https://github.com/python-cffi/cffi) | MIT-0 | Inside. Also [libffi](cffi/libffi.txt) |
| [sounddevice 0.5.0](https://github.com/spatialaudio/python-sounddevice) | MIT; Microsoft runtime | Inside. Also [PortAudio](sounddevice/PortAudio.txt) |
| [comtypes 1.5.0](https://github.com/enthought/comtypes) | MIT | Inside |
| [uiautomation 2.0.29](https://github.com/yinkaisheng/Python-UIAutomation-for-Windows) | Apache-2.0; Microsoft runtime | Inside |
| [typing_extensions 4.16.0](https://github.com/python/typing_extensions) | PSF-2.0 | Inside |

声を聞き分ける部品は、VoxBlink2 などのデータで学習されています。Palabra.ai と Third Intelligence は上のライセンスで公開しています。一方、VoxBlink2 の作者は、VoxBlink2 で学習した自分たちのモデルについて、商用利用を認めないと[書いています](https://voxblink2.github.io/)。この部品にも当てはまるかどうかは、はっきりしません。商用で使う人は確かめるか、この部品を外してください。入れる前なら `parts` の中の `haas-ja-speaker.safetensors` を消してから `install.py` を実行します。入れた後なら、打聞を閉じて `C:\Users\<名前>\Uchigiki\voice` フォルダーを消します。外しても、「自分の声を優先する」以外はそのまま使えます。

The part that tells voices apart was trained with VoxBlink2, among others. Palabra.ai and Third Intelligence publish it under the licences above. The authors of VoxBlink2 [write](https://voxblink2.github.io/) of their own model, trained with it, that no commercial application is allowed; whether that reaches this part is not clear. For commercial use, look into this or leave the part out: delete `haas-ja-speaker.safetensors` in `parts` before you run `install.py`, or close Uchigiki and delete the folder `C:\Users\<name>\Uchigiki\voice` afterwards. Everything else works without it.

Python、NumPy、sounddevice、uiautomation に入っている Microsoft の部品と、PyTorch に入っている Intel の部品は、無料ですがオープンソースではありません。入れる人と配り直す人は、[NOTICE](../NOTICE) に書いた条件に同意したことになります。

The parts of Microsoft and Intel are free of charge but not open source. Whoever installs them or passes them on agrees to the terms named in [NOTICE](../NOTICE).
