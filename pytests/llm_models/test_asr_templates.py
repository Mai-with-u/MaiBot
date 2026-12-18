from email.parser import BytesParser
from email.policy import default
from imageio_ffmpeg import get_ffmpeg_exe
from typing import Literal, Type

import base64
import io
import json
import subprocess
import wave

import httpx
import pytest

from src.config.model_configs import APIProvider, ModelInfo
from src.llm_models.exceptions import RespParseException
from src.llm_models.model_client.asr_audio import (
    prepare_chat_completions_audio,
    prepare_deepseek_audio,
    transcription_filename,
)
from src.llm_models.model_client.base_client import AudioTranscriptionRequest
from src.llm_models.model_client.openai_client import OpenaiClient
from src.llm_models.model_client.openai_responses_client import OpenAIResponsesClient


def make_wav(sample_width: int = 2, seconds: int = 1) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, sample_width, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(8000 * seconds * sample_width))
    return output.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_cls", "base_path", "kind", "identifier", "endpoint"),
    [
        (OpenaiClient, "", "asr", "deepseek-asr", "/v1/tools/asr"),
        (OpenAIResponsesClient, "/v1/", "asr", "deepseek-asr", "/v1/tools/asr"),
        (OpenaiClient, "/v1", "asr", "gpt-transcribe", "/v1/audio/transcriptions"),
        (OpenaiClient, "/v1", "asr", "FunAudioLLM/SenseVoiceSmall", "/v1/audio/transcriptions"),
        (OpenaiClient, "/v1", "llm", "whisper-1", "/v1/audio/transcriptions"),
    ],
)
async def test_asr_multipart(
    client_cls: Type[OpenaiClient],
    base_path: str,
    kind: Literal["llm", "asr"],
    identifier: str,
    endpoint: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wav = make_wav()

    def receive(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == endpoint
        assert request.headers["Authorization"] == "Bearer test-key"
        content_type = request.headers["Content-Type"]
        message = BytesParser(policy=default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
        )
        fields = {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in message.iter_parts()
        }
        expected = {"file": wav}
        if endpoint.endswith("/transcriptions"):
            expected["model"] = identifier.encode()
        assert fields == expected
        if identifier == "gpt-transcribe":
            usage = {"type": "tokens", "input_tokens": 80, "output_tokens": 12, "total_tokens": 92}
            return httpx.Response(200, json={"text": "你好", "usage": usage})
        if identifier == "whisper-1":
            return httpx.Response(200, json={"text": "你好", "usage": {"type": "duration", "seconds": 1}})
        return httpx.Response(200, json={"text": "你好"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient", lambda **kw: http_client
        )
        client = client_cls(APIProvider(name="test", api_key="test-key", base_url="https://asr.test" + base_path))
        model = ModelInfo(name="test-asr", api_provider="test", model_type=kind, model_identifier=identifier)
        result = await client.get_audio_transcriptions(AudioTranscriptionRequest(model, base64.b64encode(wav).decode()))
        assert result.content == "你好"
        if identifier == "gpt-transcribe":
            assert result.usage is not None
            assert (result.usage.prompt_tokens, result.usage.completion_tokens, result.usage.total_tokens) == (80, 12, 92)
        else:
            assert result.usage is None


def test_deepseek_converts_pcm_and_rejects_long_recordings() -> None:
    name, converted, mime = prepare_deepseek_audio(make_wav(sample_width=1))
    assert (name, mime) == ("audio.wav", "audio/wav")
    with wave.open(io.BytesIO(converted)) as wav:
        assert (wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (2, 16000, 16000)
    with pytest.raises(ValueError, match="120 秒"):
        prepare_deepseek_audio(make_wav(seconds=121))


def test_ogg_opus_can_be_uploaded_without_transcoding() -> None:
    opus = subprocess.run(
        [get_ffmpeg_exe(), "-v", "error", "-i", "pipe:0", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
        input=make_wav(),
        capture_output=True,
        timeout=10,
        check=True,
    ).stdout
    assert prepare_deepseek_audio(opus) == ("audio.ogg", opus, "audio/ogg")
    assert transcription_filename(opus) == "audio.ogg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_cls", "base_url", "custom_path", "expected_path", "response_kwargs"),
    [
        (
            OpenaiClient,
            "https://api.minimax.cn/v1",
            "/speech_to_text",
            "/v1/speech_to_text",
            {"json": {"text": "大家好啊", "duration": 1.0}},
        ),
        (
            OpenAIResponsesClient,
            "https://api.minimax.cn",
            "v1/speech_to_text",
            "/v1/speech_to_text",
            {"text": "纯文本转录", "headers": {"content-type": "text/plain; charset=utf-8"}},
        ),
    ],
)
async def test_asr_custom_transcription_path_multipart_and_passthrough(
    client_cls: Type[OpenaiClient],
    base_url: str,
    custom_path: str,
    expected_path: str,
    response_kwargs: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wav = make_wav()

    def receive(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == expected_path
        assert request.url.params["api-version"] == "2026"
        assert request.headers["X-Trace"] == "asr-1"
        content_type = request.headers["Content-Type"]
        message = BytesParser(policy=default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
        )
        fields = {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in message.iter_parts()
        }
        assert "audio_transcription_path" not in fields
        assert fields == {
            "file": wav,
            "model": b"asr-1.0",
            "language": b"zh",
        }
        return httpx.Response(200, **response_kwargs)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient", lambda **kw: http_client
        )
        client = client_cls(APIProvider(name="minimax", api_key="test-key", base_url=base_url))
        model = ModelInfo(
            name="minimax-asr",
            api_provider="minimax",
            model_type="asr",
            model_identifier="asr-1.0",
            extra_params={
                "audio_transcription_path": custom_path,
                "language": "zh",
                "headers": {"X-Trace": "asr-1"},
                "query": {"api-version": "2026"},
            },
        )
        result = await client.get_audio_transcriptions(
            AudioTranscriptionRequest(model, base64.b64encode(wav).decode(), extra_params=dict(model.extra_params))
        )
        expected_text = response_kwargs.get("text") or response_kwargs["json"]["text"]
        assert result.content == expected_text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_path",
    ["", "   ", "/", "https://evil.example/asr", "//evil.example/asr", "/../secret", "/asr?a=1", 123],
)
async def test_asr_custom_transcription_path_rejects_invalid_values(
    bad_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wav = make_wav()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500))) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient", lambda **kw: http_client
        )
        client = OpenaiClient(APIProvider(name="test", api_key="test-key", base_url="https://asr.test/v1"))
        model = ModelInfo(name="bad-asr", api_provider="test", model_type="asr", model_identifier="asr-1.0")
        with pytest.raises(ValueError, match="audio_transcription_path"):
            await client.get_audio_transcriptions(
                AudioTranscriptionRequest(
                    model,
                    base64.b64encode(wav).decode(),
                    extra_params={"audio_transcription_path": bad_path},
                )
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_cls", "audio_format", "raw_audio_factory", "expected_mime", "response_content"),
    [
        (OpenaiClient, "wav", make_wav, "audio/wav", "小米语音识别完成"),
        (
            OpenAIResponsesClient,
            "mp3",
            lambda: b"ID3\x03\x00\x00\x00\x00\x00\x00fake-mp3-frame",
            "audio/mp3",
            [{"type": "text", "text": "分段"}, {"type": "text", "text": "转录结果"}],
        ),
    ],
)
async def test_mimo_asr_chat_completions_wav_and_mp3_and_parts(
    client_cls: Type[OpenaiClient],
    audio_format: str,
    raw_audio_factory: object,
    expected_mime: str,
    response_content: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert callable(raw_audio_factory)
    raw_audio = raw_audio_factory()
    assert isinstance(raw_audio, bytes)

    def receive(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/chat/completions"
        assert request.url.params["api-version"] == "v2"
        assert request.headers["Authorization"] == "Bearer mimo-key"
        assert request.headers["X-MiMo-Trace"] == "trace-1"
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "mimo-v2.5-asr"
        assert body["asr_options"] == {"language": "auto"}
        assert body["messages"] == [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": f"data:{expected_mime};base64,{base64.b64encode(raw_audio).decode('ascii')}",
                            "format": audio_format,
                        },
                    }
                ],
            }
        ]
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": response_content}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 15, "total_tokens": 135},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient", lambda **kw: http_client
        )
        client = client_cls(APIProvider(name="xiaomi_mimo", api_key="mimo-key", base_url="https://api.xiaomimimo.com/v1"))
        model = ModelInfo(
            name="mimo-asr",
            api_provider="xiaomi_mimo",
            model_type="asr",
            model_identifier="mimo-v2.5-asr",
            extra_params={
                "asr_options": {"language": "auto"},
                "headers": {"X-MiMo-Trace": "trace-1"},
                "query": {"api-version": "v2"},
            },
        )
        result = await client.get_audio_transcriptions(
            AudioTranscriptionRequest(model, base64.b64encode(raw_audio).decode(), extra_params=dict(model.extra_params))
        )
        assert result.content == ("小米语音识别完成" if isinstance(response_content, str) else "分段转录结果")
        assert result.usage is not None
        assert (result.usage.prompt_tokens, result.usage.completion_tokens, result.usage.total_tokens) == (120, 15, 135)


@pytest.mark.asyncio
async def test_chat_completions_asr_protocol_transcodes_ogg_and_supports_custom_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opus = subprocess.run(
        [get_ffmpeg_exe(), "-v", "error", "-i", "pipe:0", "-c:a", "libopus", "-f", "ogg", "pipe:1"],
        input=make_wav(),
        capture_output=True,
        timeout=10,
        check=True,
    ).stdout

    name, transcoded, mime = prepare_chat_completions_audio(opus)
    assert (name, mime) == ("audio.wav", "audio/wav")
    with wave.open(io.BytesIO(transcoded)) as wav_file:
        assert (wav_file.getsampwidth(), wav_file.getnchannels(), wav_file.getframerate()) == (2, 1, 16000)

    def receive(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/proxy/chat"
        body = json.loads(request.content.decode("utf-8"))
        assert "asr_protocol" not in body
        assert "audio_transcription_path" not in body
        assert body["model"] == "custom-audio-chat"
        part = body["messages"][0]["content"][0]["input_audio"]
        assert part["format"] == "wav"
        assert part["data"].startswith("data:audio/wav;base64,")
        return httpx.Response(200, json={"choices": [{"message": {"content": "转码识别成功"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient", lambda **kw: http_client
        )
        client = OpenaiClient(APIProvider(name="relay", api_key="test-key", base_url="https://relay.example/v1"))
        model = ModelInfo(
            name="custom-asr",
            api_provider="relay",
            model_type="asr",
            model_identifier="custom-audio-chat",
            extra_params={"asr_protocol": "chat_completions", "audio_transcription_path": "/proxy/chat"},
        )
        result = await client.get_audio_transcriptions(
            AudioTranscriptionRequest(model, base64.b64encode(opus).decode(), extra_params=dict(model.extra_params))
        )
        assert result.content == "转码识别成功"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"choices": []}, {"choices": [{"message": {"content": None}}]}])
async def test_chat_completions_asr_missing_content_raises_parse_error(
    payload: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wav = make_wav()
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload))) as hc:
        monkeypatch.setattr("src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient", lambda **kw: hc)
        client = OpenaiClient(APIProvider(name="xiaomi_mimo", api_key="k", base_url="https://api.xiaomimimo.com/v1"))
        model = ModelInfo(name="mimo-asr", api_provider="xiaomi_mimo", model_type="asr", model_identifier="mimo-v2.5-asr")
        with pytest.raises(RespParseException, match="缺少文本内容"):
            await client.get_audio_transcriptions(AudioTranscriptionRequest(model, base64.b64encode(wav).decode()))
