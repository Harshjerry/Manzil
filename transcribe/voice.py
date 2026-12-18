import re
from contextlib import closing
from datetime import date, datetime
from typing import Literal

import boto3
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


Language = Literal["en-IN", "hi-IN"]
LANGUAGES = {"en-IN": "English (India)", "hi-IN": "हिन्दी"}


class Trip(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    train1: str = Field(pattern=r"^[0-9]{5}$")
    train2: str = Field(pattern=r"^[0-9]{5}$")
    train1_start_date: date
    train2_start_date: date
    station: str = Field(pattern=r"^[a-zA-Z]{1,5}$")

    @model_validator(mode="after")
    def validate_pair(self):
        if self.train1 == self.train2:
            raise ValueError("Use two different trains")
        self.station = self.station.upper()
        return self


DIGITS = dict(zip("zero one two three four five six seven eight nine".split(), "0123456789"))
DIGITS["oh"] = "0"
ORDINALS = ("first second third fourth fifth sixth seventh eighth ninth tenth eleventh "
            "twelfth thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth "
            "nineteenth twentieth twenty first twenty second twenty third twenty fourth "
            "twenty fifth twenty sixth twenty seventh twenty eighth twenty ninth thirtieth "
            "thirty first")
ORDINALS = re.sub(r"(twenty|thirty) ", r"\1-", ORDINALS).split()


def parse_date(value):
    value = re.sub(r"\b(the|of|on)\b", " ", value).replace("-", " ")
    value = " ".join(value.split())
    for n, word in reversed(list(enumerate(ORDINALS, 1))):
        value = re.sub(r"\b" + word.replace("-", " ") + r"\b", str(n), value)
    value = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", value)
    for fmt in ("%d %B %Y", "%B %d %Y", "%Y %m %d", "%d %m %Y", "%d/%m/%Y", "%d %b %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("Speak the day, month name and four-digit year.")


HINDI_NUMBERS = dict(zip(
    ("शून्य एक दो तीन चार पाँच छह सात आठ नौ दस ग्यारह बारह तेरह चौदह पंद्रह सोलह "
     "सत्रह अठारह उन्नीस बीस इक्कीस बाईस तेईस चौबीस पच्चीस छब्बीस सत्ताईस अट्ठाईस "
     "उनतीस तीस इकतीस").split(), map(str, range(32))))
HINDI_NUMBERS.update({"जीरो": "0", "ज़ीरो": "0", "पांच": "5", "छह": "6", "छः": "6"})
MONTHS = dict(zip(
    "जनवरी फरवरी मार्च अप्रैल मई जून जुलाई अगस्त सितंबर अक्टूबर नवंबर दिसंबर".split(),
    map(str, range(1, 13))))
MONTHS.update({"फ़रवरी": "2", "सितम्बर": "9", "नवम्बर": "11", "दिसम्बर": "12"})
LETTERS = dict(zip(
    "ए बी सी डी ई एफ जी एच आई जे के एल एम एन ओ पी क्यू आर एस टी यू वी डब्ल्यू एक्स वाई ज़ेड".split(),
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
LETTERS.update({"जेड": "Z", "डब्लू": "W"})


def hindi_letters(word):
    """Transcribe may join spoken letters, e.g. बीपीएल instead of बी पी एल."""
    remaining, code = word, ""
    while remaining and len(code) < 5:
        for name in sorted(LETTERS, key=len, reverse=True):
            if remaining.startswith(name):
                code += LETTERS[name]
                remaining = remaining[len(name):]
                break
        else:
            return word
    return word if remaining else code


def normalize_hindi(text):
    text = text.translate(str.maketrans("०१२३४५६७८९।", "0123456789 "))
    text = re.sub(r"[,.:;!?]+", " ", text)
    text = re.sub(r"(पहली|दूसरी) ट्रेन", lambda m: "ट्रेन " + ("1" if m[1] == "पहली" else "2"), text)
    text = re.sub(r"ट्रेन\s*(एक|दो|1|2)\s*(?:की|का)?\s*", r" train \1 ", text)
    text = re.sub(r"(?:शुरू होने की |चलने की |प्रस्थान की |स्टार्ट )?(?:तारीख़?|दिनांक|डेट)", " date ", text)
    text = re.sub(r"(?:कनेक्टिंग |जंक्शन )?स्टेशन(?: का कोड| कोड)?", " station ", text)
    text = text.replace("दो हज़ार ", "दो हजार ").replace("दो हजार ", "2000 ")
    words = []
    for word in text.split():
        if word in {"है", "और", "नंबर", "नम्बर", "को"}:
            continue
        value = HINDI_NUMBERS.get(word, MONTHS.get(word, hindi_letters(word)))
        if words and words[-1] == "2000" and value.isdigit() and len(value) <= 2:
            words[-1] = str(2000 + int(value))
        else:
            words.append(value)
    return " ".join(words)


class Prediction(BaseModel):
    state: str = Field(validation_alias=AliasChoices("state", "verdict"))
    catch_probability: float = Field(ge=0, le=1)
    margin_min: float | None = Field(default=None, allow_inf_nan=False)


def voice_input(train1, train2, train1_start_date, train2_start_date, station) -> list[str]:
    trip = Trip(train1=train1, train2=train2, train1_start_date=train1_start_date,
                train2_start_date=train2_start_date, station=station)
    return [trip.train1, trip.train2, trip.train1_start_date.isoformat(),
            trip.train2_start_date.isoformat(), trip.station]


def voice_output(prediction: Prediction | dict, language="en-IN") -> bytes:
    prediction = Prediction.model_validate(prediction)
    if language not in LANGUAGES:
        raise ValueError("Unsupported language.")
    hindi = language == "hi-IN"
    labels = {
        "SAFE": ("Your connection looks safe.", "आपकी अगली ट्रेन मिलने की अच्छी संभावना है।"),
        "WATCH": ("Watch this connection.", "अपनी अगली ट्रेन के समय पर नज़र रखें।"),
        "AT_RISK": ("Your connection is at risk.", "आपकी अगली ट्रेन छूटने का खतरा है।"),
        "MISSED": ("You will likely miss the connection.", "आपकी अगली ट्रेन छूटने की संभावना है।"),
        "LOW_CONFIDENCE_STALE": ("Live updates are stale. Check the station boards.",
                                 "जानकारी पुरानी है। स्टेशन के सूचना बोर्ड की जाँच करें।"),
    }
    if prediction.state not in labels:
        raise ValueError("Unknown prediction state.")
    message = labels[prediction.state][int(hindi)]
    probability = round(100 * prediction.catch_probability)
    message += (f" अगली ट्रेन मिलने की संभावना {probability} प्रतिशत है।" if hindi else
                f" Estimated chance of making it is {probability} percent.")
    margin = prediction.margin_min
    if margin is not None:
        if hindi:
            suffix = "बचेंगे" if margin >= 0 else "कम पड़ेंगे"
            message += f" ट्रेन बदलने के लिए {abs(margin):g} मिनट {suffix}।"
        elif margin >= 0:
            message += f" You should have {margin:g} minutes to spare after transferring."
        else:
            message += f" You may be {abs(margin):g} minutes short."
    return synthesize(message, language)


def synthesize(message, language):
    response = boto3.Session().client("polly").synthesize_speech(
        Text=message, OutputFormat="mp3", VoiceId="Aditi", Engine="standard", LanguageCode=language)
    with closing(response["AudioStream"]) as stream:
        return stream.read()
