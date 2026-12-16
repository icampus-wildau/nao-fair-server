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
LISTENING_TIMEOUT_SECS = 3.5
CONTEXT_RESET_TIMEOUT_SECS = 30.0
THINKING_TIMEOUT_SECS = 20.0
UNMUTE_DELAY_SECS = 0.3
GLADIA_REGION = "eu-west"
GLADIA_ENDPOINTING = 0.5
GLADIA_MAX_UTTERANCE_SECS = 10
GLADIA_AUDIO_ENHANCER = True
GLADIA_LANGUAGE = "de"
