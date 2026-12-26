# Offline embedding components

## Bekko Embedding v1 A25M

[Yuichi Tateno (hotchpotch)](https://huggingface.co/hotchpotch/bekko-embedding-v1-a25m)
publishes the model under the [MIT license](licenses/LICENSE-Bekko).
The source for this distribution is the author's
[BF16 GGUF at revision e66a79c](https://huggingface.co/hotchpotch/bekko-embedding-v1-a25m-GGUF/tree/e66a79ccc629ecce20a9c54c55bf3d5a8d7a4b13).

The distributed `model.gguf` is a modified copy. This project quantized all 53
BF16 matrices directly to Q4_0, keeping 27 F32 tensors unchanged. The conversion
used the Windows CPU build of llama.cpp b13721.

~~~text
llama-quantize.exe --pure bekko-embedding-v1-a25m-BF16.gguf model.gguf Q4_0 8
~~~

| Artifact | SHA-256 |
| --- | --- |
| Upstream BF16 | `f85eda97336c37afd448a280153cd96f0bb19abfc4b3ae753f0aaaa9e093d559` |
| Distributed Q4_0 | `ae8a84b4f37c0e9deefed77bcf32b15ef0215b71715fe156fa19d98433c65676` |

## Windows x64 CPU runtime

`win-x64/` contains unmodified files from the ggml authors'
[llama.cpp b13721 release](https://github.com/ggml-org/llama.cpp/releases/tag/b13721)
at [commit 9835ebd](https://github.com/ggml-org/llama.cpp/tree/9835ebd03ce75497e8c6ab04397d1ef4a5c47ebe).
The source archive for these binaries is `llama-b13721-bin-win-cpu-x64.zip`
(SHA-256 `70a96c31253011ed1950834ecb530e59a69054539a57d09ac87f83ca1ceea9a4`).
The subset includes the server, supporting libraries, LLVM OpenMP and all
14 CPU backends. The quantization tool is a build-time utility.

Keep these notices with redistributions.

| Component | Included license or attribution |
| --- | --- |
| llama.cpp and ggml | [MIT](licenses/LICENSE-llama-cpp) |
| LLVM OpenMP | [Apache 2.0 with LLVM exceptions](licenses/LICENSE-LLVM-OpenMP) |
| [BoringSSL 0.20261208.0](https://github.com/google/boringssl/tree/0.20261208.0) | [Apache 2.0 and notices](licenses/LICENSE-BoringSSL) |
| cpp-httplib | [MIT](licenses/LICENSE-cpp-httplib) |
| JSON for Modern C++ | [MIT](licenses/LICENSE-jsonhpp) |
| Wuffs | [MIT and Apache 2.0](licenses/LICENSE-wuffs) |
| miniaudio | [Public domain or MIT No Attribution](licenses/LICENSE-miniaudio) |
| subprocess.h | [Public domain](licenses/LICENSE-subprocess) |
| rotate-bits | [MIT](licenses/LICENSE-rotate-bits) |
| xxHash | [BSD 2-Clause](licenses/LICENSE-xxhash) |
| SHA-256 | [Public domain](licenses/LICENSE-sha256) |
| [SHA-1 in C](https://github.com/ggml-org/llama.cpp/blob/b13721/vendor/hash/sha1/sha1.c) | Public domain, Steve Reid |
