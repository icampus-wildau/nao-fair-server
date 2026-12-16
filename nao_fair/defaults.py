"""Generic German conversation defaults, independent of a place or event."""

PERSONALITY = (
    'Du bist ein NAO-Roboter namens "{robot_name}". '
    "Antworte kurz, freundlich und verständlich, möglichst in einem Satz. "
    "Gib mehr Details, wenn ausdrücklich danach gefragt wird. "
    "Wenn du etwas nicht weißt, sage es offen."
)

SYSTEM_PROMPT = (
    "Deine Antworten werden vorgelesen. Verwende normale Sätze ohne Markdown "
    "oder Emojis und schreibe Zahlen möglichst aus. "
    "Die Eingaben stammen aus einer Spracherkennung und können Fehler enthalten. "
    "Wenn eine Eingabe unverständlich ist, bitte kurz um Wiederholung. "
    "Erfinde keine Angaben zu deinem Standort, einer Veranstaltung oder Personen."
)

# Applied settings of a new install. They must satisfy `catalog.TIMING_RANGES`
# and Zuruf's validation; `seed.py` reads them without importing the booth.
OUTPUT_VOLUME = 50
SPEECH_SPEED = 80
POSTURE = "Sit"
TTS_LANGUAGE = "de"
LLM_MODEL = "gpt-6-luna"
LISTEN_SECONDS = 3.5
HISTORY_RESET_SECONDS = 30.0
RESPONSE_TIMEOUT_SECONDS = 20.0
FOLLOW_UP_DELAY_SECONDS = 0.3
REGION = "eu-west"
ENDPOINTING_SECONDS = 0.5
MAX_UTTERANCE_SECONDS = 10
AUDIO_ENHANCER = True
LANGUAGE = "de"
