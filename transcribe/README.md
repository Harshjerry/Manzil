# SaveGap voice endpoints

Both operations accept JSON and require AWS SigV4 for service `execute-api` in `ap-south-1`. The caller needs `execute-api:Invoke` on the two resources below. Keep signing credentials server-side.

    arn:aws:execute-api:ap-south-1:689732334608:0e5mwye2ai/$default/POST/voice/collect
    arn:aws:execute-api:ap-south-1:689732334608:0e5mwye2ai/$default/POST/voice/speak

Select Indian English (`en-IN`) or Hindi (`hi-IN`) once and use the same language for all calls.

## Collect five spoken answers

    POST https://0e5mwye2ai.execute-api.ap-south-1.amazonaws.com/voice/collect

1. Start with `{"language":"en-IN"}`.
2. On HTTP 200 with `status: "ask"`, play the MP3 in `promptBase64`. Wait for playback to finish, then record one answer for `field`. If `retry` is true, repeat that field.
3. Submit the clip to the same URL with the latest token.

       {"language":"en-IN","token":"...","format":"webm","audioBase64":"..."}

4. On HTTP 202 with `status: "processing"`, wait two seconds and poll the same URL with `{"language":"en-IN","token":"..."}`. Always use the newest token. Send one poll at a time and omit audio.
5. Repeat until HTTP 200 with `status: "done"`. The result preserves train numbers as strings, followed by each train's start date at its origin and the connecting station code.

       {"status":"done","values":["12002","12919","2026-12-21","2026-12-22","BPL"]}

Use standard base64 without a data URL prefix. Each recording can be up to 2 MiB before encoding. Formats include webm, wav, mp3, mp4, m4a, ogg, flac and amr. Tokens expire after 15 minutes. Restart if the token expires. Avoid logging tokens or recordings.

## Speak a prediction

    POST https://0e5mwye2ai.execute-api.ap-south-1.amazonaws.com/voice/speak?language=en-IN
    POST https://0e5mwye2ai.execute-api.ap-south-1.amazonaws.com/voice/speak?language=hi-IN

Send the prediction as JSON. The response is binary `audio/mpeg`.

    {"verdict":"SAFE","catch_probability":0.95,"margin_min":25}

Use `verdict` or `state` with SAFE, WATCH, AT_RISK, MISSED or LOW_CONFIDENCE_STALE. Probability ranges from 0 to 1. Margin is optional. HTTP 403 indicates an authorization problem, 422 indicates invalid input or token, and 502 indicates a service failure.

## Lambda runtime

Package `handlers.py` and `voice.py` at the ZIP root with the dependencies in `requirements.txt` for Python 3.12 on Linux x86_64. Entry points are `handlers.collect` and `handlers.speak`. Collection uses `SAVEGAP_BUCKET` and `VOICE_TOKEN_SECRET` (at least 32 random bytes). Run offline tests from the repository root with `python -m unittest transcribe.test_handlers`.
