from flask import Flask, request, jsonify

import os
import json
import hmac
import sqlite3

from datetime import datetime, timezone, timedelta
from functools import wraps

from dotenv import load_dotenv
from openai import OpenAI


# ============================================================
# Flask App
# ============================================================

app = Flask(__name__)


# ============================================================
# Konfiguration laden
# ============================================================

# Datei auf PythonAnywhere:
#
# /home/DEINUSERNAME/.smartweather.env

load_dotenv(
    os.path.expanduser("~/.smartweather.env")
)


# ============================================================
# Umgebungsvariablen
# ============================================================

SMARTWEATHER_API_KEY = (
    os.getenv("SMARTWEATHER_API_KEY")
    or os.getenv("CHIRPSTACK_API_KEY")
)

OPENAI_API_KEY = os.getenv(
    "OPENAI_API_KEY"
)

OPENAI_MODEL = os.getenv(
    "OPENAI_MODEL",
    "gpt-6-luna"
)


# ============================================================
# Konfiguration prüfen
# ============================================================

if not SMARTWEATHER_API_KEY:
    print(
        "WARNUNG: SMARTWEATHER_API_KEY "
        "wurde nicht gefunden!"
    )

if not OPENAI_API_KEY:
    print(
        "WARNUNG: OPENAI_API_KEY wurde nicht gefunden. "
        "Es wird auf das regelbasierte System "
        "zurueckgefallen."
    )


# ============================================================
# OpenAI Client
# ============================================================

openai_client = None

if OPENAI_API_KEY:
    openai_client = OpenAI(
        api_key=OPENAI_API_KEY
    )


# ============================================================
# SQLite Datenbank
# ============================================================

DATABASE = os.path.join(
    os.path.dirname(
        os.path.abspath(__file__)
    ),
    "smartweather.db"
)


def get_db_connection():

    connection = sqlite3.connect(
        DATABASE
    )

    connection.row_factory = sqlite3.Row

    return connection


def init_database():

    connection = get_db_connection()

    connection.execute("""
        CREATE TABLE IF NOT EXISTS measurements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            dev_eui TEXT,
            temperature REAL NOT NULL,
            pressure REAL NOT NULL,
            humidity REAL NOT NULL
        )
    """)

    connection.commit()
    connection.close()


init_database()


# ============================================================
# API-Key Authentifizierung
# ============================================================

def require_api_key(function):

    @wraps(function)
    def decorated_function(*args, **kwargs):

        received_key = request.headers.get(
            "X-Api-Key"
        )

        if not SMARTWEATHER_API_KEY:

            print(
                "FEHLER: SMARTWEATHER_API_KEY "
                "ist serverseitig nicht konfiguriert."
            )

            return jsonify({
                "error": "Server configuration error"
            }), 500


        if not received_key:

            return jsonify({
                "error": "Unauthorized",
                "message":
                    "Missing or invalid X-Api-Key header."
            }), 401


        if not hmac.compare_digest(
            received_key,
            SMARTWEATHER_API_KEY
        ):

            return jsonify({
                "error": "Unauthorized",
                "message":
                    "Missing or invalid X-Api-Key header."
            }), 401


        return function(
            *args,
            **kwargs
        )

    return decorated_function


# ============================================================
# Zeitstempel parsen
# ============================================================

def parse_timestamp(timestamp_string):

    if not timestamp_string:
        return None

    try:

        # Falls ChirpStack ein Z am Ende liefert:
        timestamp_string = timestamp_string.replace(
            "Z",
            "+00:00"
        )

        timestamp = datetime.fromisoformat(
            timestamp_string
        )


        # Falls keine Zeitzone enthalten ist:
        if timestamp.tzinfo is None:

            timestamp = timestamp.replace(
                tzinfo=timezone.utc
            )


        return timestamp.astimezone(
            timezone.utc
        )


    except ValueError:

        return None


# ============================================================
# Aktuellsten Messwert laden
# ============================================================

def get_latest_measurement():

    connection = get_db_connection()

    measurement = connection.execute("""
        SELECT
            id,
            timestamp,
            dev_eui,
            temperature,
            pressure,
            humidity
        FROM measurements
        ORDER BY id DESC
        LIMIT 1
    """).fetchone()

    connection.close()

    return measurement


# ============================================================
# Luftdrucktrend berechnen
# ============================================================

def calculate_pressure_trend(
    latest_measurement
):

    if latest_measurement is None:

        return {
            "status": "insufficient_data",
            "trend": "unknown",
            "trend_label":
                "Keine Messdaten vorhanden"
        }


    latest_timestamp = parse_timestamp(
        latest_measurement["timestamp"]
    )


    if latest_timestamp is None:

        return {
            "status": "insufficient_data",
            "trend": "unknown",
            "trend_label":
                "Zeitstempel ungueltig"
        }


    latest_pressure = float(
        latest_measurement["pressure"]
    )

    latest_id = latest_measurement["id"]

    dev_eui = latest_measurement["dev_eui"]


    # --------------------------------------------------------
    # Vorherige Messwerte laden
    # --------------------------------------------------------

    connection = get_db_connection()


    if dev_eui:

        previous_measurements = connection.execute("""
            SELECT
                id,
                timestamp,
                pressure
            FROM measurements
            WHERE
                id < ?
                AND dev_eui = ?
            ORDER BY id DESC
            LIMIT 100
        """, (
            latest_id,
            dev_eui
        )).fetchall()

    else:

        previous_measurements = connection.execute("""
            SELECT
                id,
                timestamp,
                pressure
            FROM measurements
            WHERE id < ?
            ORDER BY id DESC
            LIMIT 100
        """, (
            latest_id,
        )).fetchall()


    connection.close()


    target_timestamp = (
        latest_timestamp
        - timedelta(hours=3)
    )


    best_measurement = None
    best_difference = None
    best_timestamp = None


    for measurement in previous_measurements:

        timestamp = parse_timestamp(
            measurement["timestamp"]
        )

        if timestamp is None:
            continue


        age_hours = (
            latest_timestamp - timestamp
        ).total_seconds() / 3600.0


        if age_hours < 2.0 or age_hours > 4.0:
            continue


        difference_to_target = abs(
            (
                timestamp
                - target_timestamp
            ).total_seconds()
        )


        if (
            best_difference is None
            or
            difference_to_target < best_difference
        ):

            best_difference = (
                difference_to_target
            )

            best_measurement = measurement
            best_timestamp = timestamp


    if best_measurement is None:

        return {
            "status": "insufficient_data",

            "trend": "unknown",

            "trend_label":
                "Noch nicht genuegend Messdaten",

            "message":
                "Für den Luftdrucktrend werden "
                "mindestens etwa zwei Stunden "
                "Messhistorie benötigt."
        }


    reference_pressure = float(
        best_measurement["pressure"]
    )


    elapsed_hours = (
        latest_timestamp
        - best_timestamp
    ).total_seconds() / 3600.0



    pressure_change = (
        latest_pressure
        - reference_pressure
    )

    normalized_change_3h = (
        pressure_change
        / elapsed_hours
        * 3.0
    )


    if normalized_change_3h >= 5.0:

        trend = "strongly_rising"
        trend_label = "stark steigend"


    elif normalized_change_3h > 2.0:

        trend = "rising"
        trend_label = "steigend"


    elif normalized_change_3h <= -5.0:

        trend = "strongly_falling"
        trend_label = "stark fallend"


    elif normalized_change_3h < -2.0:

        trend = "falling"
        trend_label = "fallend"


    else:

        trend = "stable"
        trend_label = "stabil"


    return {

        "status":
            "ok",

        "trend":
            trend,

        "trend_label":
            trend_label,

        "current_pressure":
            round(
                latest_pressure,
                1
            ),

        "reference_pressure":
            round(
                reference_pressure,
                1
            ),

        "change_hpa":
            round(
                pressure_change,
                1
            ),

        "normalized_change_3h_hpa":
            round(
                normalized_change_3h,
                1
            ),

        "period_hours":
            round(
                elapsed_hours,
                2
            ),

        "reference_timestamp":
            best_measurement["timestamp"]
    }


# ============================================================
# Luftdrucktrend als Text für OpenAI
# ============================================================

def pressure_trend_for_ai(
    pressure_trend
):

    if pressure_trend["status"] != "ok":

        return (
            "Für den Luftdrucktrend liegen noch "
            "nicht genügend historische Daten vor."
        )


    return (
        f"Der Luftdrucktrend ist "
        f"{pressure_trend['trend_label']}. "
        f"Die auf drei Stunden normierte "
        f"Druckänderung beträgt "
        f"{pressure_trend['normalized_change_3h_hpa']:+.1f} "
        f"hPa."
    )


# ============================================================
# Regelbasierte Kleidungsempfehlung
#
# Fallback falls OpenAI nicht verfügbar ist.
# ============================================================

def create_rule_recommendation(
    temperature,
    pressure,
    humidity,
    pressure_trend
):

    recommendation = {

        "upper_body": "",
        "lower_body": "",
        "shoes": "",
        "additional": [],
        "summary": ""
    }


    # --------------------------------------------------------
    # Temperatur
    # --------------------------------------------------------

    if temperature < 0:

        recommendation["upper_body"] = (
            "Winterjacke mit Pullover"
        )

        recommendation["lower_body"] = (
            "Warme lange Hose"
        )

        recommendation["shoes"] = (
            "Warme, geschlossene Schuhe"
        )

        recommendation["summary"] = (
            "Sehr kalte Temperaturen. "
            "Warme Winterkleidung wird empfohlen."
        )


    elif temperature < 8:

        recommendation["upper_body"] = (
            "Warme Jacke mit Pullover"
        )

        recommendation["lower_body"] = (
            "Lange Hose"
        )

        recommendation["shoes"] = (
            "Geschlossene Schuhe"
        )

        recommendation["summary"] = (
            "Kuehle Temperaturen. "
            "Eine warme Jacke ist sinnvoll."
        )


    elif temperature < 15:

        recommendation["upper_body"] = (
            "Uebergangsjacke oder Pullover"
        )

        recommendation["lower_body"] = (
            "Lange Hose"
        )

        recommendation["shoes"] = (
            "Geschlossene Schuhe"
        )

        recommendation["summary"] = (
            "Milde bis kuehle Temperaturen. "
            "Eine leichte Jacke wird empfohlen."
        )


    elif temperature < 20:

        recommendation["upper_body"] = (
            "Pullover oder leichte Jacke"
        )

        recommendation["lower_body"] = (
            "Lange Hose"
        )

        recommendation["shoes"] = (
            "Leichte geschlossene Schuhe"
        )

        recommendation["summary"] = (
            "Milde Temperaturen. "
            "Leichte Uebergangskleidung passt gut."
        )


    elif temperature < 25:

        recommendation["upper_body"] = (
            "T-Shirt oder leichter Pullover"
        )

        recommendation["lower_body"] = (
            "Leichte lange Hose"
        )

        recommendation["shoes"] = (
            "Leichte Schuhe"
        )

        recommendation["summary"] = (
            "Angenehme Temperaturen. "
            "Leichte Kleidung ist ausreichend."
        )


    elif temperature < 30:

        recommendation["upper_body"] = (
            "T-Shirt"
        )

        recommendation["lower_body"] = (
            "Kurze oder leichte lange Hose"
        )

        recommendation["shoes"] = (
            "Leichte Schuhe"
        )

        recommendation["summary"] = (
            "Warme Temperaturen. "
            "Leichte Sommerkleidung wird empfohlen."
        )


    else:

        recommendation["upper_body"] = (
            "Leichtes T-Shirt"
        )

        recommendation["lower_body"] = (
            "Kurze Hose"
        )

        recommendation["shoes"] = (
            "Sehr leichte Schuhe"
        )

        recommendation["summary"] = (
            "Sehr warme Temperaturen. "
            "Luftige Sommerkleidung wird empfohlen."
        )


    # --------------------------------------------------------
    # Luftfeuchtigkeit
    # --------------------------------------------------------

    if humidity >= 80:

        recommendation["additional"].append(
            "Die Luftfeuchtigkeit ist sehr hoch. "
            "Atmungsaktive Kleidung ist empfehlenswert."
        )


    elif humidity <= 30:

        recommendation["additional"].append(
            "Die Luft ist sehr trocken."
        )


    # --------------------------------------------------------
    # Luftdrucktrend
    # --------------------------------------------------------

    if pressure_trend["status"] == "ok":

        if pressure_trend["trend"] == "strongly_falling":

            recommendation["additional"].append(
                "Der Luftdruck fällt deutlich. "
                "Eine leichte wetterfeste Zusatzschicht "
                "kann sinnvoll sein."
            )


        elif pressure_trend["trend"] == "falling":

            recommendation["additional"].append(
                "Der Luftdruck zeigt einen fallenden Trend. "
                "Eine zusätzliche leichte Jacke kann "
                "sinnvoll sein."
            )


    return recommendation


# ============================================================
# OpenAI Kleidungsempfehlung
# ============================================================

def create_ai_recommendation(
    temperature,
    pressure,
    humidity,
    pressure_trend
):

    if openai_client is None:

        raise RuntimeError(
            "OpenAI API ist nicht konfiguriert."
        )


    recommendation_schema = {

        "type": "object",

        "properties": {

            "upper_body": {
                "type": "string"
            },

            "lower_body": {
                "type": "string"
            },

            "shoes": {
                "type": "string"
            },

            "additional": {
                "type": "array",

                "items": {
                    "type": "string"
                }
            },

            "summary": {
                "type": "string"
            }
        },

        "required": [
            "upper_body",
            "lower_body",
            "shoes",
            "additional",
            "summary"
        ],

        "additionalProperties": False
    }


    trend_text = pressure_trend_for_ai(
        pressure_trend
    )


    response = openai_client.responses.create(

        model=OPENAI_MODEL,

        instructions="""
Du bist die Empfehlungskomponente einer smarten
Wetterstation.

Deine Aufgabe ist es, anhand gemessener Umgebungsdaten
eine kurze und praktische Kleidungsempfehlung auf
Deutsch zu erstellen.

Beachte folgende Regeln:

- Die Temperatur ist der wichtigste Faktor.
- Die Luftfeuchtigkeit darf ergänzend berücksichtigt werden.
- Zusätzlich kann ein Luftdrucktrend bereitgestellt werden.
- Ein Luftdrucktrend darf nur als ergänzender Kontext
  verwendet werden.
- Auch ein fallender Luftdrucktrend stellt keine sichere
  Regen- oder Unwettervorhersage dar.
- Behaupte daher niemals, dass es aufgrund der Messwerte
  sicher regnen, schneien oder stürmen wird.
- Bei deutlich fallendem Luftdruck darf eine leichte
  wetterfeste Zusatzschicht empfohlen werden.
- Empfehle konkrete und alltagstaugliche Kleidung.
- Verwende ausschließlich die bereitgestellten Messwerte.
- Halte die Empfehlung kurz und verständlich.
- Die Empfehlung ist für die Anzeige in einer
  Smartphone-App vorgesehen.
""",

        input=f"""
Aktuelle Messwerte der Wetterstation:

Temperatur:
{temperature:.1f} °C

Luftdruck:
{pressure:.1f} hPa

Luftfeuchtigkeit:
{humidity:.1f} %

Luftdruckentwicklung:
{trend_text}

Erstelle daraus eine passende Kleidungsempfehlung.
""",

        text={
            "format": {

                "type":
                    "json_schema",

                "name":
                    "clothing_recommendation",

                "schema":
                    recommendation_schema,

                "strict":
                    True
            }
        }
    )


    if not response.output_text:

        raise RuntimeError(
            "OpenAI hat keine Empfehlung geliefert."
        )


    recommendation = json.loads(
        response.output_text
    )


    return recommendation


# ============================================================
# Öffentlicher Health Check
# ============================================================

@app.route(
    "/",
    methods=["GET"]
)
def index():

    return jsonify({

        "service":
            "Smart Weather API",

        "status":
            "online"
    })


# ============================================================
# ChirpStack HTTP Integration
#
# POST /smartweather/chirpstack?event=up
#
# Header:
# X-Api-Key
# ============================================================

@app.route(
    "/smartweather/chirpstack",
    methods=["POST"]
)
@require_api_key
def chirpstack_event():

    event = request.args.get(
        "event"
    )


    # Momentan nur Uplinks verarbeiten
    if event != "up":

        return jsonify({
            "status": "ignored",
            "event": event
        }), 200


    data = request.get_json(
        silent=True
    )


    if not data:

        return jsonify({
            "error":
                "No JSON payload received"
        }), 400


    try:

        # ----------------------------------------------------
        # Sensordaten
        # ----------------------------------------------------

        weather = data["object"]


        temperature = float(
            weather["temperature"]
        )

        pressure = float(
            weather["pressure"]
        )

        humidity = float(
            weather["humidity"]
        )


        # ----------------------------------------------------
        # Plausibilitätsprüfung
        # ----------------------------------------------------

        if not -50 <= temperature <= 80:

            raise ValueError(
                "Temperature out of valid range"
            )


        if not 300 <= pressure <= 1200:

            raise ValueError(
                "Pressure out of valid range"
            )


        if not 0 <= humidity <= 100:

            raise ValueError(
                "Humidity out of valid range"
            )


        # ----------------------------------------------------
        # Device Info
        # ----------------------------------------------------

        device_info = data.get(
            "deviceInfo",
            {}
        )


        dev_eui = device_info.get(
            "devEui"
        )


        # ----------------------------------------------------
        # Zeitstempel
        # ----------------------------------------------------

        timestamp = data.get(
            "time"
        )


        if not timestamp:

            timestamp = (
                datetime
                .now(timezone.utc)
                .isoformat()
            )


        # ----------------------------------------------------
        # SQLite speichern
        # ----------------------------------------------------

        connection = get_db_connection()


        connection.execute("""
            INSERT INTO measurements (
                timestamp,
                dev_eui,
                temperature,
                pressure,
                humidity
            )
            VALUES (?, ?, ?, ?, ?)
        """, (

            timestamp,
            dev_eui,
            temperature,
            pressure,
            humidity

        ))


        connection.commit()
        connection.close()


        print(
            "Wetterdaten gespeichert: "
            f"{temperature:.2f} C, "
            f"{pressure:.1f} hPa, "
            f"{humidity:.2f} %"
        )


        return jsonify({
            "status":
                "success"
        }), 200


    except (
        KeyError,
        TypeError,
        ValueError
    ) as error:

        print(
            "Fehler beim Verarbeiten "
            "des ChirpStack Events:",
            error
        )


        return jsonify({

            "error":
                "Invalid ChirpStack payload",

            "details":
                str(error)

        }), 400


# ============================================================
# Aktuellsten Messwert 
#
# GET /smartweather/latest
# ============================================================

@app.route(
    "/smartweather/latest",
    methods=["GET"]
)
@require_api_key
def latest_weather():

    measurement = (
        get_latest_measurement()
    )


    if measurement is None:

        return jsonify({
            "error":
                "No measurements available"
        }), 404


    pressure_trend = (
        calculate_pressure_trend(
            measurement
        )
    )


    return jsonify({

        "id":
            measurement["id"],

        "timestamp":
            measurement["timestamp"],

        "dev_eui":
            measurement["dev_eui"],

        "temperature":
            measurement["temperature"],

        "pressure":
            measurement["pressure"],

        "humidity":
            measurement["humidity"],

        "pressure_trend":
            pressure_trend
    })


# ============================================================
# Luftdrucktrend separat abrufen

# GET /smartweather/pressure-trend
# ============================================================

@app.route(
    "/smartweather/pressure-trend",
    methods=["GET"]
)
@require_api_key
def pressure_trend_endpoint():

    measurement = (
        get_latest_measurement()
    )


    if measurement is None:

        return jsonify({
            "error":
                "No measurements available"
        }), 404


    pressure_trend = (
        calculate_pressure_trend(
            measurement
        )
    )


    return jsonify({
        "measurement_id":
            measurement["id"],

        "timestamp":
            measurement["timestamp"],

        "pressure":
            measurement["pressure"],

        "pressure_trend":
            pressure_trend
    })


# ============================================================
# KI Kleidungsempfehlung
#
# GET /smartweather/recommendation
# ============================================================

@app.route(
    "/smartweather/recommendation",
    methods=["GET"]
)
@require_api_key
def weather_recommendation():

    measurement = (
        get_latest_measurement()
    )


    if measurement is None:

        return jsonify({
            "error":
                "No measurements available"
        }), 404


    temperature = float(
        measurement["temperature"]
    )

    pressure = float(
        measurement["pressure"]
    )

    humidity = float(
        measurement["humidity"]
    )


    # --------------------------------------------------------
    # Luftdrucktrend
    # --------------------------------------------------------

    pressure_trend = (
        calculate_pressure_trend(
            measurement
        )
    )


    # --------------------------------------------------------
    # KI versuchen
    # --------------------------------------------------------

    try:

        recommendation = (
            create_ai_recommendation(
                temperature,
                pressure,
                humidity,
                pressure_trend
            )
        )


        recommendation_source = (
            "openai"
        )


    # --------------------------------------------------------
    # Fallback
    # --------------------------------------------------------

    except Exception as error:

        print(
            "OpenAI API Fehler:",
            str(error)
        )


        recommendation = (
            create_rule_recommendation(
                temperature,
                pressure,
                humidity,
                pressure_trend
            )
        )


        recommendation_source = (
            "rules"
        )


    # --------------------------------------------------------
    # Ergebnis für Smartphone-App
    # --------------------------------------------------------

    return jsonify({

        "weather": {

            "id":
                measurement["id"],

            "timestamp":
                measurement["timestamp"],

            "temperature":
                temperature,

            "pressure":
                pressure,

            "humidity":
                humidity,

            "pressure_trend":
                pressure_trend
        },


        "recommendation":
            recommendation,


        "recommendation_source":
            recommendation_source
    })