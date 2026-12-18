"""API Gateway HTTP API v2 Lambda handlers. Each invocation handles one turn."""
import base64
import hmac
import json
import logging
import os
import re
import time
from contextlib import closing
from uuid import uuid4

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from . import voice
else:
    import voice


QUESTIONS = [
    ("train1", "Say the first train number, one digit at a time.",
     "पहली ट्रेन का नंबर एक एक अंक करके बोलिए।"),
    ("train2", "Say the second train number, one digit at a time.",
     "दूसरी ट्रेन का नंबर एक एक अंक करके बोलिए।"),
    ("train1_start_date", "When does the first train leave its origin? Say day, month and year.",
     "पहली ट्रेन अपने शुरुआती स्टेशन से किस तारीख को चलती है? दिन, महीना और साल बोलिए।"),
    ("train2_start_date", "When does the second train leave its origin? Say day, month and year.",
     "दूसरी ट्रेन अपने शुरुआती स्टेशन से किस तारीख को चलती है? दिन, महीना और साल बोलिए।"),
    ("station", "Spell the connecting station code, one letter at a time.",
     "जहाँ ट्रेन बदलनी है, उस स्टेशन का कोड एक एक अक्षर करके बोलिए।"),
]


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: voice.Language
    token: str | None = Field(default=None, max_length=2048)
    audioBase64: str | None = Field(default=None, max_length=2800000)
    format: str | None = Field(default=None, pattern="^(webm|wav|mp3|mp4|m4a|ogg|flac|amr)$")


def sign(payload):
    secret = os.environ["VOICE_TOKEN_SECRET"].encode()
    if len(secret) < 32:
        raise RuntimeError("Set a random signing secret of at least 32 bytes")
    return hmac.digest(secret, payload.encode(), "sha256").hex()


def pack(language, answers, job=None, source=None):
    data = [language, answers, job, source, int(time.time()) + 900]
    payload = base64.urlsafe_b64encode(json.dumps(data).encode()).decode()
    return payload + "." + sign(payload)


def unpack(token, language):
    payload, _, signature = token.partition(".")
    if not signature.isascii() or not hmac.compare_digest(sign(payload), signature):
        raise ValueError("Invalid token")
    lang, answers, job, source, expires = json.loads(base64.urlsafe_b64decode(payload))
    if lang != language or time.time() >= expires:
        raise ValueError("Restart this conversation")
    return answers, job, source


def prompt(language, answers, retry=False):
    i = len(answers)
    field, english, hindi = QUESTIONS[i]
    message = hindi if language == "hi-IN" else english
    if retry:
        message = ("कृपया फिर से बोलिए। " if language == "hi-IN" else "Please try again. ") + message
    audio = voice.synthesize(message, language)
    return {"status": "ask", "field": field, "prompt": message, "retry": retry,
            "promptBase64": base64.b64encode(audio).decode(), "token": pack(language, answers)}


def parse_answer(text, language, answers):
    if language == "hi-IN":
        text = voice.normalize_hindi(text)
    text = re.sub(r"[,.:;!?।]+", " ", text.lower()).strip()
    if len(answers) < 2:
        digits = "".join(voice.DIGITS.get(w, w) for w in text.replace("-", " ").split())
        if not re.fullmatch("[0-9]{5}", digits) or digits in answers:
            raise ValueError("Invalid or duplicate train")
        return digits
    if len(answers) < 4:
        return voice.parse_date(text).isoformat()
    station = re.sub(r"[\s-]", "", text)
    if not re.fullmatch("[a-z]{1,5}", station):
        raise ValueError("Invalid station code")
    return station.upper()


def cleanup(s3, bucket, keys, aws, job):
    actions = [(s3.delete_object, dict(Bucket=bucket, Key=k)) for k in keys]
    if job:
        actions.append((aws.delete_transcription_job, dict(TranscriptionJobName=job)))
    for action, args in actions:
        try:
            action(**args)
        except (ClientError, BotoCoreError):
            logging.warning("Voice cleanup failed for %s", job)


def advance(turn):
    lang = turn.language
    if turn.token is None:
        if turn.audioBase64 is not None or turn.format is not None:
            raise ValueError("Start with language alone")
        return prompt(lang, [])
    answers, job, source = unpack(turn.token, lang)
    bucket = os.environ["SAVEGAP_BUCKET"]
    if not job:
        if not turn.audioBase64 or not turn.format:
            raise ValueError("Audio required")
        data = base64.b64decode(turn.audioBase64, validate=True)
        if not 0 < len(data) <= 2 * 1024 * 1024:
            raise ValueError("Invalid recording size")
    elif turn.audioBase64 is not None or turn.format is not None:
        raise ValueError("Poll without audio")
    session = boto3.Session()
    s3, aws = session.client("s3"), session.client("transcribe")
    if not job:
        job = "savegap-" + uuid4().hex
        source = f"voice/{job}.{turn.format}"
        s3.put_object(Bucket=bucket, Key=source, Body=data)
        try:
            aws.start_transcription_job(
                TranscriptionJobName=job, LanguageCode=lang, MediaFormat=turn.format,
                Media={"MediaFileUri": f"s3://{bucket}/{source}"},
                OutputBucketName=bucket, OutputKey=f"voice/{job}.json")
        except (ClientError, BotoCoreError):
            cleanup(s3, bucket, [source], aws, None)
            raise
        return {"status": "processing", "token": pack(lang, answers, job, source)}

    info = aws.get_transcription_job(TranscriptionJobName=job)["TranscriptionJob"]
    status = info["TranscriptionJobStatus"]
    if status in ("QUEUED", "IN_PROGRESS"):
        return {"status": "processing", "token": turn.token}
    output = f"voice/{job}.json"
    if status == "COMPLETED":
        with closing(s3.get_object(Bucket=bucket, Key=output)["Body"]) as stream:
            records = json.load(stream)["results"]["transcripts"]
        try:
            answer = parse_answer(records[0]["transcript"] if records else "", lang, answers)
        except ValueError:
            result = prompt(lang, answers, retry=True)
        else:
            answers.append(answer)
            result = (prompt(lang, answers) if len(answers) < 5 else
                      {"status": "done", "values": voice.voice_input(*answers)})
    else:
        result = prompt(lang, answers, retry=True)
    cleanup(s3, bucket, [source, output], aws, job)
    return result


def proxy(event, output=False):
    headers = {"content-type": "application/json", "cache-control": "no-store"}
    try:
        raw = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw, validate=True)
        body = json.loads(raw)
        if output:
            lang = (event.get("queryStringParameters") or {}).get("language")
            audio = voice.voice_output(body, lang)
            headers["content-type"] = "audio/mpeg"
            return {"statusCode": 200, "headers": headers, "isBase64Encoded": True,
                    "body": base64.b64encode(audio).decode()}
        result = advance(Turn.model_validate(body))
        code = 202 if result["status"] == "processing" else 200
    except ValueError:
        code, result = 422, {"detail": "Check language, token and request fields."}
    except (ClientError, BotoCoreError, KeyError, RuntimeError):
        code, result = 502, {"detail": "Voice service unavailable. Check AWS configuration."}
    return {"statusCode": code, "headers": headers, "body": json.dumps(result)}


def collect(event, context):
    return proxy(event)


def speak(event, context):
    return proxy(event, output=True)
