import base64
import io
import json
import unittest
from unittest.mock import patch

from . import handlers


@patch.dict("os.environ", SAVEGAP_BUCKET="test", VOICE_TOKEN_SECRET="x" * 32)
class HandlerTests(unittest.TestCase):
    def test_joined_station(self):
        for text in ("बीपीएल", "बी पीएल", "बी पी एल"):
            self.assertEqual(handlers.parse_answer(text, "hi-IN", [""] * 4), "BPL")

    @patch("transcribe.handlers.boto3.Session")
    def test_conversation(self, session):
        aws = session.return_value.client.return_value
        aws.synthesize_speech.side_effect = lambda **kw: {"AudioStream": io.BytesIO(b"mp3")}
        def request(expected=200, language="hi-IN", **fields):
            response = handlers.collect({"body": json.dumps(dict(language=language, **fields))}, None)
            self.assertEqual(response["statusCode"], expected)
            return json.loads(response["body"])

        step = request()
        self.assertEqual(step["field"], "train1")
        request(422, token=step["token"] + "x")
        request(422, language="en-IN", token=step["token"])
        for field, text in [("train1", "123"), ("train1", "०१२३४"), ("train2", "12919"),
                            ("train1_start_date", "२१ दिसंबर २०२६"),
                            ("train2_start_date", "२२ दिसंबर २०२६"), ("station", "बी पी एल")]:
            self.assertEqual(step["field"], field)
            self.assertEqual(base64.b64decode(step["promptBase64"]), b"mp3")
            pending = request(202, token=step["token"], format="webm", audioBase64="YQ==")
            self.assertEqual(aws.start_transcription_job.call_args.kwargs["LanguageCode"], "hi-IN")
            aws.get_transcription_job.side_effect = [
                {"TranscriptionJob": {"TranscriptionJobStatus": s}} for s in ("IN_PROGRESS", "COMPLETED")]
            self.assertEqual(request(202, token=pending["token"]), pending)
            data = {"results": {"transcripts": [{"transcript": text}]}}
            aws.get_object.return_value = {"Body": io.BytesIO(json.dumps(data).encode())}
            step = request(token=pending["token"])
            if text == "123":
                self.assertTrue(step["retry"])
        self.assertEqual(step, {"status": "done", "values": [
            "01234", "12919", "2026-12-21", "2026-12-22", "BPL"]})
        self.assertEqual(aws.delete_object.call_count, 12)
        self.assertEqual(aws.delete_transcription_job.call_count, 6)

    @patch("transcribe.handlers.voice.synthesize", return_value=b"mp3")
    def test_output(self, synth):
        result = handlers.speak({"queryStringParameters": {"language": "en-IN"},
                                 "body": '{"verdict":"SAFE","catch_probability":0.95}'}, None)
        self.assertEqual(result["headers"]["content-type"], "audio/mpeg")
        self.assertTrue(result["isBase64Encoded"])
        self.assertEqual(base64.b64decode(result["body"]), b"mp3")
        self.assertIn("95 percent", synth.call_args.args[0])
