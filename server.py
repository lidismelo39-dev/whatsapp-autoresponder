"""Asistente WhatsApp externo de un bar (gratis, solo stdlib).

Número propio del negocio (SIM aparte) con AutoResponder, que manda
POST JSON {"query": {"sender":..., "message":..., "chatId":...}} y
este servidor responde {"replies": [{"message": "..."}]}.

Flujo del cliente:
  saludo (hola / buenos días / cómo estás) -> responde igual y ofrece
  servicios -> 1 música del bar, 2 carta, 3 menú del día,
               4 reservar mesa, 5 ver la cola
  pedir <canción> / enlace de YouTube -> entra en la cola del bar
  carta / menú del día -> lo guardado por el dueño
  ¿cuánto cuesta el pincho? / ¿tenéis caña? -> precio de la carta
  reservar -> pregunta nombre, personas, día y hora, paso a paso
  mi reserva / cancelar reserva
  gracias / adiós / eso es todo -> al terminar pide calificar el
  servicio con estrellas de Google y da el enlace de reseñas
  valorar / reseña / estrellas -> enlace de reseñas de Google

Dueño, desde otro WhatsApp: manda el PIN y el menú completo con
precios y se guarda (carta, o menú del día si la primera línea lo
dice). Ejemplo:
  1234
  CARTA
  Pincho de tortilla 2,50 €
  Caña 1,80 €
PIN en la variable BAR_MENU_PIN (cambiar antes de publicar; 1234 es
solo para probar). «<PIN> borrar» vacía carta y menú del día.
El enlace de reseñas de Google se configura en BAR_GOOGLE_REVIEW_URL
(o «google_review_url» en respuestas.json), o el dueño lo guarda
escribiendo el PIN y el enlace del local en un mensaje.

Notificación al bar: el bot solo responde cuando le escriben, no
puede avisar solo por WhatsApp. El aviso llega al panel del bar
(/panel abierto en su pantalla): al entrar una reserva nueva suena
una alarma, parpadea un aviso grande y la reserva aparece en la
lista, donde el bar puede confirmarla o cancelarla. El sonido se
activa una vez con el botón «Activar sonido» (el navegador lo exige).

Arranque: python server.py (puerto PORT, por defecto 8792).
Opcionales: BAR_MENU_PIN, BAR_ADMIN_CODE, BAR_GOOGLE_REVIEW_URL,
AR_SECRET (header X-Api-Key).
Datos junto al servidor: cola.json, menu.json, reservas.json.
"""
import json
import os
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "respuestas.json"), encoding="utf-8") as f:
    R = json.load(f)
SECRET = os.environ.get("AR_SECRET", "")
ADMIN_CODE = os.environ.get("BAR_ADMIN_CODE", "")
MENU_PIN = os.environ.get("BAR_MENU_PIN", "") or ADMIN_CODE or "1224"
GOOGLE_REVIEW_URL = (os.environ.get("BAR_GOOGLE_REVIEW_URL", "")
                     or os.environ.get("GOOGLE_REVIEW_URL", "")
                     or R.get("google_review_url", "")).strip()
MAX_POR_PERSONA = int(R.get("max_por_persona", 2))
MAX_COLA = int(R.get("max_cola", 50))

lock = threading.Lock()
esperando_opcion = {}    # chat_id -> True tras mostrar servicios
esperando_cancion = {}   # chat_id -> True tras elegir música
reserva_en_curso = {}    # chat_id -> dict con los pasos de la reserva
esperando_eleccion = {}  # chat_id -> 5 canciones para escoger (1-5)
esperando_dueno = {}     # chat_id -> acción del menú del dueño


def cargar(nombre, defecto):
    try:
        with open(os.path.join(HERE, nombre), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return defecto


def guardar(nombre, datos):
    ruta = os.path.join(HERE, nombre)
    with open(ruta + ".tmp", "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False)
    os.replace(ruta + ".tmp", ruta)


estado = cargar("cola.json", {"sonando": None, "cola": [], "abierto": True,
                              "siguiente_id": 1})
menu_guardado = cargar("menu.json", {"carta": None, "menu_dia": None,
                                     "lista_predeterminada": [],
                                     "duenos": [], "config": {}})
reservas = cargar("reservas.json", {"lista": [], "siguiente_id": 1})


def normalizar(texto):
    texto = unicodedata.normalize("NFD", (texto or "").lower().strip())
    return "".join(c for c in texto if unicodedata.category(c) != "Mn")


# ---------- Reseñas de Google (estrellas) ----------

def enlace_resenas():
    """Enlace guardado por el dueño con PIN, o el configurado."""
    return (menu_guardado.get("google_review_url")
            or GOOGLE_REVIEW_URL or "").strip()


def texto_resena():
    enlace = enlace_resenas()
    if not enlace:
        return ""
    plantilla = R.get(
        "resena_google",
        "⭐ ¿Nos ayudas? Califica nuestro servicio de atención con "
        "las estrellas de Google aquí:\n{enlace}")
    return plantilla.replace("{enlace}", enlace)


def con_resena(texto):
    """Añade la petición de reseña al terminar la conversación."""
    resena = texto_resena()
    return texto + "\n\n" + resena if resena else texto


# ---------- Carta / menú del día guardados por el dueño con PIN ----------

PRECIO_RE = re.compile(
    r"(\d+(?:[.,]\d{1,2})?)\s*(?:€|euros?\b)|€\s*(\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE)


def parsear_items(texto):
    items = []
    for linea in texto.splitlines():
        linea = linea.strip(" \t-–—•·*")
        m = PRECIO_RE.search(linea)
        if not m:
            continue
        precio = (m.group(1) or m.group(2)).replace(".", ",")
        if "," not in precio:
            precio += ",00"
        elif len(precio.split(",")[1]) == 1:
            precio += "0"
        nombre = re.sub(r"\s+", " ",
                        (linea[:m.start()] + linea[m.end():])
                        .strip(" \t-–—:·."))
        if len(nombre) >= 2:
            items.append({"nombre": nombre, "precio": precio + " €"})
    return items


def pin_actual():
    return str((menu_guardado.get("config") or {}).get("pin") or MENU_PIN)

def guardar_con_pin(original):
    texto = re.sub(r"(?<!\d)" + re.escape(pin_actual()) + r"(?!\d)", "", original)
    texto = re.sub(r"(?i)\bpin\b\s*:?", "", texto).strip(" \n-–—:")
    if normalizar(texto) in ("borrar", "vaciar", "eliminar"):
        with lock:
            menu_guardado.update({"carta": None, "menu_dia": None})
            guardar("menu.json", menu_guardado)
        return ["🗑️ Carta y menú del día borrados."]
    # Enlace del local para las reseñas de Google: PIN + enlace.
    m_url = re.search(r"https?://[^\s]+", texto)
    enlace_guardado = None
    if m_url:
        enlace_guardado = m_url.group(0).rstrip(".,;:)>\"'")
        texto = (texto[:m_url.start()] + texto[m_url.end():]).strip(
            " \n-–—:")
        texto = re.sub(r"(?i)\b(reseñas?|resenas?|google|enlace|link)\b"
                       r"\s*:?", "", texto).strip(" \n-–—:")
        with lock:
            menu_guardado["google_review_url"] = enlace_guardado
            guardar("menu.json", menu_guardado)
    items = parsear_items(texto)
    if not items:
        if enlace_guardado:
            return ["⭐ Enlace de reseñas de Google guardado:\n"
                    f"{enlace_guardado}\n\nAl terminar de hablar con "
                    "cada cliente le pediré que califique el servicio "
                    "con las estrellas de Google."]
        return ["📌 Para guardar la carta mándame el PIN y el menú con "
                "precios, una línea por producto. Ejemplo:\n"
                f"{pin_actual()}\nCARTA\nPincho de tortilla 2,50 €\n"
                "Caña 1,80 €\nVino tinto 2,00 €\n\n"
                "⭐ Y para las reseñas, mándame el PIN y el enlace "
                "del local en Google."]
    primera = normalizar(texto.splitlines()[0]) if texto.splitlines() else ""
    tipo = "menu_dia" if "menu del dia" in primera else "carta"
    with lock:
        menu_guardado[tipo] = {"texto": texto, "items": items,
                               "fecha": int(time.time())}
        guardar("menu.json", menu_guardado)
    nombre_tipo = "menú del día" if tipo == "menu_dia" else "carta"
    resumen = "\n".join(f"• {i['nombre']}: {i['precio']}" for i in items[:15])
    extra = ("\n⭐ Enlace de reseñas de Google guardado también."
             if enlace_guardado else "")
    return [f"✅ {nombre_tipo.capitalize()} guardado con {len(items)} "
            f"producto(s) con precio:\n{resumen}\n\n"
            f"Ya puedo responder precios a los clientes.{extra}"]


SINONIMOS = [{"cana", "cerveza", "birra"}, {"pincho", "pintxo"},
             {"cafe", "cortado"}]
VACIAS = {"de", "la", "el", "los", "las", "con", "y", "en", "a",
          "un", "una", "precio", "cuesta", "vale", "teneis", "hay"}


def tokens(texto):
    salida = set()
    for t in re.findall(r"[a-z0-9]+", normalizar(texto)):
        if t in VACIAS or len(t) < 3:
            continue
        salida.add(t[:-2] if t.endswith("es") and len(t) > 4 else
                   t[:-1] if t.endswith("s") and len(t) > 3 else t)
    return salida


def todos_items():
    items = []
    for tipo in ("carta", "menu_dia"):
        if menu_guardado.get(tipo):
            items += menu_guardado[tipo]["items"]
    return items


def buscar_precio(mensaje):
    consulta = tokens(mensaje)
    if not consulta:
        return []
    encontrados = []
    for item in todos_items():
        suyos = tokens(item["nombre"])
        if not suyos:
            continue
        aciertos = sum(1 for t in suyos if t in consulta or
                       any(t in g and consulta & g for g in SINONIMOS))
        if aciertos and aciertos >= len(suyos) - 1:
            encontrados.append((aciertos / len(suyos), item))
    encontrados.sort(key=lambda x: -x[0])
    return [i for _, i in encontrados[:5]]


def texto_guardado(tipo):
    datos = menu_guardado.get(tipo)
    if datos:
        titulo = "🍽️ Menú del día" if tipo == "menu_dia" else "📋 Carta"
        return f"{titulo}\n{datos['texto']}"
    otro = menu_guardado.get("carta" if tipo == "menu_dia" else "menu_dia")
    if otro:
        return otro["texto"]
    return R.get("sin_carta", "Aún no tengo la carta guardada.")


# ---------- Reservas de mesa ----------

def texto_reserva(r):
    estado_txt = {"pendiente": "⏳ pendiente de confirmar",
                  "confirmada": "✅ confirmada",
                  "cancelada": "❌ cancelada"}.get(r["estado"], r["estado"])
    tel = f", tel. {r['telefono']}" if r.get("telefono") else ""
    return (f"Reserva nº {r['id']}: {r['nombre']}{tel}, {r['personas']} "
            f"persona(s), {r['dia']} a las {r['hora']} — {estado_txt}")


def mesas_total():
    try:
        return max(0, int(menu_guardado.get("config",{}).get("mesas", 0)))
    except Exception:
        return 0


def mesas_ocupadas(dia, hora):
    return sum(1 for r in reservas["lista"]
               if r["estado"] != "cancelada"
               and normalizar(str(r.get("dia",""))) == normalizar(str(dia))
               and str(r.get("hora","")) == str(hora))


def crear_reserva(chat_id, sender, datos):
    with lock:
        r = {"id": reservas["siguiente_id"], "chat_id": chat_id,
             "sender": sender, "estado": "pendiente",
             "creada": int(time.time()), **datos}
        reservas["siguiente_id"] += 1
        reservas["lista"].append(r)
        guardar("reservas.json", reservas)
    return r


def parsear_hora(msg):
    m = re.search(r"\b(\d{1,2})[:.h](\d{2})\b", msg)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    m = re.search(r"\ba las (\d{1,2})\b", msg)
    if m and int(m.group(1)) < 24:
        hora = int(m.group(1))
        if "noche" in msg or "tarde" in msg:
            hora = hora + 12 if hora < 12 else hora
        return f"{hora:02d}:00"
    return None


def paso_reserva(chat_id, sender, original):
    """Avanza la reserva paso a paso; devuelve la respuesta."""
    datos = reserva_en_curso.setdefault(chat_id, {})
    msg = normalizar(original)
    if msg in ("cancelar", "salir", "no"):
        reserva_en_curso.pop(chat_id, None)
        return ["Reserva cancelada. Escribe *servicios* si necesitas algo."]
    # Relleno de golpe si el mensaje ya trae datos.
    m = re.search(r"para (\d{1,2})\s*(?:personas?)?\b", msg)
    if m and "personas" not in datos:
        datos["personas"] = int(m.group(1))
    for dia in ("hoy", "manana", "pasado manana"):
        if dia in msg and "dia" not in datos:
            datos["dia"] = dia.replace("manana", "mañana")
    m = re.search(r"\b(\d{1,2}/\d{1,2}(?:/\d{2,4})?)\b", msg)
    if m and "dia" not in datos:
        datos["dia"] = m.group(1)
    hora = parsear_hora(msg)
    if hora and "hora" not in datos:
        datos["hora"] = hora
    m = re.search(r"a nombre de\s+(.+)", original, re.IGNORECASE)
    if m and "nombre" not in datos:
        datos["nombre"] = m.group(1).strip(" .")[:40]

    paso = datos.get("paso")
    if paso == "nombre" and "nombre" not in datos:
        datos["nombre"] = original.strip()[:40]
    elif paso == "telefono" and "telefono" not in datos:
        digitos = re.sub(r"\D", "", original)
        if len(digitos) >= 9:
            datos["telefono"] = original.strip()[:20]
        else:
            return ["Dime un número de teléfono válido, por ejemplo *600 123 456*."]
    elif paso == "personas" and "personas" not in datos:
        m = re.search(r"\d{1,2}", msg)
        if m:
            datos["personas"] = int(m.group())
    elif paso == "dia" and "dia" not in datos:
        datos["dia"] = original.strip()[:30]
    elif paso == "hora" and "hora" not in datos:
        datos["hora"] = parsear_hora(msg) or (
            f"{int(msg):02d}:00" if msg.isdigit() and int(msg) < 24 else None)
        if not datos["hora"]:
            datos.pop("hora")
            return ["No entendí la hora 😅 Dime por ejemplo *21:30*."]
    if "personas" in datos and not 1 <= datos["personas"] <= 30:
        datos.pop("personas")
        datos["paso"] = "personas"
        return ["¿Para cuántas personas? Dime un número, por ejemplo *4*."]

    for campo, pregunta in (
            ("nombre", "📅 Vamos a reservar. ¿Cuál es tu nombre completo?"),
            ("telefono", "¿Cuál es tu número de teléfono?"),
            ("personas", "¿Para cuántas personas?"),
            ("dia", "¿Qué día? Puedes decir *hoy*, *mañana* o una fecha."),
            ("hora", "¿A qué hora? Por ejemplo *21:30*.")):
        if campo not in datos:
            datos["paso"] = campo
            return [pregunta]
    total = mesas_total()
    if total and mesas_ocupadas(datos.get("dia"), datos.get("hora")) >= total:
        reserva_en_curso.pop(chat_id, None)
        return [f"😔 Lo siento, para el {datos.get('dia')} a las "
                f"{datos.get('hora')} ya están todas las mesas reservadas. "
                "Prueba con otra hora o escribe *servicios*."]
    reserva_en_curso.pop(chat_id, None)
    r = crear_reserva(chat_id, sender, {k: datos.get(k, "") for k in
                                        ("nombre", "telefono", "personas",
                                         "dia", "hora")})
    return [f"✅ ¡Reserva recibida! {texto_reserva(r)}.\n"
            "El bar la ve ahora mismo en su pantalla y te la confirma. "
            "Escribe *mi reserva* para verla o *cancelar reserva* "
            "para anularla.\n\n" + texto_resena()]


# ---------- Música del bar ----------

def youtube_id(texto):
    m = re.search(r"(?:youtube\.com/(?:watch\?v=|shorts/|live/)|youtu\.be/)"
                  r"([A-Za-z0-9_-]{11})", texto or "")
    return m.group(1) if m else None


def titulo_youtube(video_id):
    try:
        url = ("https://www.youtube.com/oembed?format=json&url="
               + urllib.parse.quote(
                   f"https://www.youtube.com/watch?v={video_id}"))
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read()).get("title")
    except Exception:
        return None


def vista_publica(item):
    if not item:
        return None
    return {k: item.get(k) for k in
            ("id", "titulo", "mesa", "nombre", "youtube_id", "busqueda_url")}


def texto_cola():
    with lock:
        sonando, cola = estado["sonando"], list(estado["cola"])
    if not sonando and not cola:
        return R["cola_vacia"]
    lineas = []
    if sonando:
        lineas.append(f"▶️ Sonando ahora: {sonando['titulo']}")
    if cola:
        lineas.append("🎵 En cola:")
        for i, item in enumerate(cola[:10], 1):
            mesa = f" (mesa {item['mesa']})" if item.get("mesa") else ""
            lineas.append(f"{i}. {item['titulo']}{mesa}")
        if len(cola) > 10:
            lineas.append(f"…y {len(cola) - 10} más.")
    return "\n".join(lineas)


def pedir_cancion(texto_original, chat_id, nombre):
    mesa = None
    m = re.search(r"\bmesa\s*(\d{1,3})\b", normalizar(texto_original))
    titulo = texto_original.strip()
    if m:
        mesa = m.group(1)
        titulo = re.sub(r"(?i)\bmesa\s*\d{1,3}\b", "", titulo).strip(" -–—")
    vid = youtube_id(titulo)
    if vid:
        titulo = titulo_youtube(vid) or "Canción de YouTube"
    titulo = re.sub(r"\s+", " ", titulo).strip()
    if len(titulo) < 2 or len(titulo) > 120:
        return [R["pedir_cancion"]]
    with lock:
        if not estado["abierto"]:
            return [R["cerrado"]]
        clave = normalizar(titulo)
        for i, item in enumerate(estado["cola"], 1):
            if normalizar(item["titulo"]) == clave:
                return [f"🎵 «{item['titulo']}» ya está en la cola, "
                        f"en la posición {i}."]
        if estado["sonando"] and normalizar(estado["sonando"]["titulo"]) == clave:
            return [f"▶️ «{titulo}» está sonando ahora mismo."]
        mias = [i for i in estado["cola"] if i["chat_id"] == chat_id]
        if chat_id and len(mias) >= MAX_POR_PERSONA:
            return [f"Ya tienes {len(mias)} canciones en la cola. "
                    "Espera a que suene una o escribe *cancelar*."]
        if len(estado["cola"]) >= MAX_COLA:
            return ["La cola está llena ahora mismo. Prueba en un rato. 🎵"]
        item = {"id": estado["siguiente_id"], "titulo": titulo, "mesa": mesa,
                "chat_id": chat_id, "nombre": nombre,
                "hora": int(time.time()), "youtube_id": vid,
                "busqueda_url": "https://www.youtube.com/results?search_query="
                                + urllib.parse.quote(titulo)}
        estado["siguiente_id"] += 1
        estado["cola"].append(item)
        posicion = len(estado["cola"])
        guardar("cola.json", estado)
    extra = f" (mesa {mesa})" if mesa else ""
    vuelta = ("\nEscribe *menú del dueño* para volver a tus opciones."
              if es_dueno(chat_id) else "")
    return [f"✅ «{titulo}»{extra} entró en la cola en la posición {posicion}.\n"
            "Escribe *mi turno* para ver cómo va o *cola* para ver la lista."
            + vuelta]


def mi_turno(chat_id):
    with lock:
        sonando, cola = estado["sonando"], list(estado["cola"])
    lineas = []
    if sonando and sonando["chat_id"] == chat_id:
        lineas.append(f"▶️ Tu canción está sonando: {sonando['titulo']}")
    for i, item in enumerate(cola, 1):
        if item["chat_id"] == chat_id:
            lineas.append(f"🎵 «{item['titulo']}» va en la posición {i} "
                          f"de {len(cola)}.")
    return ["\n".join(lineas)] if lineas else [R["sin_pedido"]]


def cancelar_canciones(chat_id):
    with lock:
        antes = len(estado["cola"])
        estado["cola"] = [i for i in estado["cola"] if i["chat_id"] != chat_id]
        quitadas = antes - len(estado["cola"])
        if quitadas:
            guardar("cola.json", estado)
    return [f"🗑️ Quité {quitadas} canción(es) tuya(s) de la cola."] \
        if quitadas else [R["sin_pedido"]]


def avanzar():
    with lock:
        estado["sonando"] = estado["cola"].pop(0) if estado["cola"] else None
        guardar("cola.json", estado)
        return vista_publica(estado["sonando"])


def cambiar_reserva(reserva_id, nuevo_estado):
    with lock:
        for r in reservas["lista"]:
            if r["id"] == reserva_id:
                r["estado"] = nuevo_estado
                guardar("reservas.json", reservas)
                return r
    return None


def admin(comando, resto=""):
    if comando == "saltar":
        nueva = avanzar()
        return [f"⏭️ Saltada. Ahora suena: {nueva['titulo']}" if nueva
                else "⏭️ Saltada. La cola quedó vacía."]
    if comando == "vaciar":
        with lock:
            estado["cola"] = []
            guardar("cola.json", estado)
        return ["🗑️ Cola vaciada (la que suena sigue)."]
    if comando in ("cerrar", "abrir"):
        with lock:
            estado["abierto"] = comando == "abrir"
            guardar("cola.json", estado)
        return ["🔓 Pedidos abiertos." if comando == "abrir"
                else "🔒 Pedidos cerrados."]
    if comando == "reservas":
        activas = [r for r in reservas["lista"] if r["estado"] != "cancelada"]
        return ["\n".join(texto_reserva(r) for r in activas[-15:])] \
            if activas else ["No hay reservas."]
    if comando in ("confirmar", "cancelar") and resto.isdigit():
        r = cambiar_reserva(int(resto),
                            "confirmada" if comando == "confirmar"
                            else "cancelada")
        return [texto_reserva(r)] if r else ["No existe esa reserva."]
    return ["Comandos admin: saltar, vaciar, cerrar, abrir, reservas, "
            "confirmar <nº>, cancelar <nº>."]



# ---------- Dueño del bar (PIN) y lista predeterminada ----------

def es_dueno(chat_id):
    return bool(chat_id) and chat_id in (menu_guardado.get("duenos") or [])

def registrar_dueno(chat_id):
    if chat_id and not es_dueno(chat_id):
        with lock:
            menu_guardado.setdefault("duenos", []).append(chat_id)
            guardar("menu.json", menu_guardado)

def menu_dueno():
    return ("🔑 *Menú del dueño*\n"
            "1️⃣ Guardar la carta con precios\n"
            "2️⃣ Guardar el menú del día\n"
            "3️⃣ ¿Cada cuánto cambia el menú del día?\n"
            "4️⃣ Lista de canciones (suena cuando no hay pedidos)\n"
            "5️⃣ Ver las reservas\n"
            "6️⃣ Enlace de reseñas de Google\n"
            "7️⃣ Pedir una canción\n"
            "8️⃣ Cambiar mi PIN\n"
            "9️⃣ ¿Cuántas mesas tiene el bar?\n\n"
            "Escribe el número. Para volver aquí escribe *menú del dueño*.")

def guardar_lista(texto):
    lineas=[re.sub(r"^\s*\d+[.)-]\s*","",l).strip(" -–—•·*")
            for l in texto.splitlines()]
    lineas=[l for l in lineas if len(l)>=2 and normalizar(l) not in
            ("lista de canciones","lista","canciones")]
    if not lineas:
        return None
    items=[]
    for titulo in lineas[:100]:
        vid=youtube_id(titulo)
        items.append({"titulo": (titulo_youtube(vid) or titulo) if vid else titulo,
                      "youtube_id": vid, "mesa": None, "nombre": "Bar",
                      "busqueda_url": "https://www.youtube.com/results?search_query="
                      + urllib.parse.quote(titulo)})
    with lock:
        menu_guardado["lista_predeterminada"]=items
        guardar("menu.json", menu_guardado)
    return items

def buscar_canciones(consulta):
    """5 resultados reales de YouTube sin clave: página de resultados
    de YouTube y, si falla, Invidious público."""
    try:
        url=("https://www.youtube.com/results?search_query="
             +urllib.parse.quote(consulta)+"&sp=EgIQAQ%253D%253D&hl=es&gl=ES")
        req=urllib.request.Request(url, headers={
            "User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept-Language":"es-ES"})
        with urllib.request.urlopen(req, timeout=10) as r:
            html=r.read().decode("utf-8","ignore")
        salida=[]; vistos=set()
        for vid,titulo in re.findall(
                r'"videoRenderer":\{"videoId":"([\w-]{11})".*?"title":\{"runs":\[\{"text":"(.*?)"\}',
                html):
            if vid in vistos:
                continue
            vistos.add(vid)
            try:
                titulo=json.loads('"'+titulo+'"')
            except Exception:
                pass
            if len(titulo.split())<3:
                continue
            salida.append({"titulo": titulo, "youtube_id": vid})
            if len(salida)>=5:
                break
        if salida:
            return salida
    except Exception:
        pass
    for base in ("https://yt.chocolatemoo53.com",):
        try:
            url=(base+"/api/v1/search?q="+urllib.parse.quote(consulta)
                 +"&type=video&region=ES")
            req=urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                datos=json.loads(r.read())
            salida=[]
            for d in datos:
                if d.get("type")=="video" and d.get("title") and d.get("videoId"):
                    salida.append({"titulo": d["title"], "youtube_id": d["videoId"]})
                if len(salida)>=5:
                    break
            if salida:
                return salida
        except Exception:
            pass
    return []

def ofrecer_cinco(consulta, chat_id, nombre):
    if youtube_id(consulta):
        return pedir_cancion(consulta, chat_id, nombre)
    mesa=None
    m=re.search(r"\bmesa\s*(\d{1,3})\b", normalizar(consulta))
    limpia=consulta
    if m:
        mesa=m.group(1)
        limpia=re.sub(r"(?i)\bmesa\s*\d{1,3}\b","",consulta).strip(" -–—")
    opciones=buscar_canciones(limpia)
    if not opciones:
        opciones=buscar_canciones(limpia)
    if not opciones:
        esperando_cancion[chat_id]=True
        return ["🎵 No pude buscar canciones ahora mismo. "
                "Escribe otra vez el nombre del cantante o de la canción "
                "y te doy 5 opciones para escoger."]
    for o in opciones:
        o["mesa"]=mesa
    esperando_eleccion[chat_id]=opciones
    lineas=[f"{i}. {o['titulo']}" for i,o in enumerate(opciones,1)]
    return ["🎵 Escoge una canción escribiendo su número:\n" + "\n".join(lineas)
            + "\n\nEscribe *servicios* para volver al inicio."]

def paso_dueno(chat_id, sender, original):
    msg=normalizar(original)
    accion=esperando_dueno.get(chat_id)
    if accion=="mesas":
        m=re.search(r"\d{1,3}", msg)
        if not m:
            return ["Dime cuántas mesas tiene el bar, solo el número. Ejemplo: *12*"]
        with lock:
            menu_guardado.setdefault("config",{})["mesas"]=int(m.group())
            guardar("menu.json",menu_guardado)
        esperando_dueno.pop(chat_id,None)
        return [f"✅ Guardado: el bar tiene {m.group()} mesas. Cuando estén todas reservadas a una hora, ya no acepto más reservas para esa hora.\n\n"+menu_dueno()]
    if accion=="carta":
        esperando_dueno.pop(chat_id,None)
        return guardar_con_pin(pin_actual()+"\nCARTA\n"+original)
    if accion=="menu_dia":
        esperando_dueno.pop(chat_id,None)
        return guardar_con_pin(pin_actual()+"\nMENÚ DEL DÍA\n"+original)
    if accion=="frecuencia":
        if msg in ("1","cada dia","todos los dias","diario"):
            with lock:
                menu_guardado.setdefault("config",{})["menu_frecuencia"]="cada día"
                guardar("menu.json",menu_guardado)
            esperando_dueno.pop(chat_id,None)
            return ["✅ Guardado: el menú del día cambia cada día.\n\n"+menu_dueno()]
        if msg in ("2","dias concretos","dias especificos"):
            esperando_dueno[chat_id]="frecuencia_dias"
            return ["¿Qué días cambia? Escríbelo, por ejemplo: *sábado y domingo*."]
        return ["Escribe *1* si cambia cada día o *2* si cambia días concretos."]
    if accion=="frecuencia_dias":
        with lock:
            menu_guardado.setdefault("config",{})["menu_frecuencia"]=original.strip()[:80]
            guardar("menu.json",menu_guardado)
        esperando_dueno.pop(chat_id,None)
        return [f"✅ Guardado: el menú del día cambia {original.strip()}.\n\n"+menu_dueno()]
    if accion=="lista":
        esperando_dueno.pop(chat_id,None)
        items=guardar_lista(original)
        if not items:
            return ["No vi canciones. Escribe *servicios* y elige la opción 4 otra vez."]
        return ["✅ Lista guardada con "+str(len(items))+" canción(es). Sonará cuando no haya pedidos en la cola.\n\n"+menu_dueno()]
    if accion=="resena":
        esperando_dueno.pop(chat_id,None)
        return guardar_con_pin(pin_actual()+" "+original)
    if accion=="cambiar_pin":
        nuevo=re.sub(r"\D","",original)
        if not (4 <= len(nuevo) <= 8):
            return ["El PIN nuevo tiene que tener entre 4 y 8 números. Escríbelo otra vez, solo números."]
        with lock:
            menu_guardado.setdefault("config",{})["pin"]=nuevo
            guardar("menu.json",menu_guardado)
        esperando_dueno.pop(chat_id,None)
        return ["✅ PIN cambiado. Tu PIN nuevo es "+nuevo+". El anterior ya no sirve.\n\n"+menu_dueno()]
    if msg in ("1","carta"):
        esperando_dueno[chat_id]="carta"
        return ["📋 Mándame la carta completa, una línea por producto con su precio. Ejemplo:\nPincho de tortilla 2,50 €\nCaña 1,80 €"]
    if msg in ("2","menu del dia"):
        esperando_dueno[chat_id]="menu_dia"
        return ["🍽️ Mándame el menú del día completo, con precios si los tiene."]
    if msg=="3":
        esperando_dueno[chat_id]="frecuencia"
        return ["¿El menú del día cambia *1* cada día o *2* días concretos (por ejemplo sábado y domingo)?"]
    if msg in ("4","lista de canciones","lista"):
        esperando_dueno[chat_id]="lista"
        return ["🎵 Mándame las canciones de la lista, una por línea. Sonarán cuando no haya pedidos."]
    if msg in ("5","reservas","ver reservas"):
        activas=[r for r in reservas["lista"] if r["estado"]!="cancelada"]
        return ["\n".join(texto_reserva(r) for r in activas[-15:]) if activas else "No hay reservas."]
    if msg=="6":
        esperando_dueno[chat_id]="resena"
        return ["⭐ Pégame el enlace del local en Google para pedir las estrellas al terminar."]
    if msg=="7":
        esperando_cancion[chat_id]=True
        return [R["pedir_cancion"]]
    if msg in ("9","mesas","cuantas mesas"):
        esperando_dueno[chat_id]="mesas"
        actual=mesas_total()
        return [f"🪑 ¿Cuántas mesas tiene el bar?"+(f" Ahora mismo tengo guardadas {actual}." if actual else "")+" Escríbeme solo el número, por ejemplo *12*."]
    if msg in ("8","cambiar pin","cambiar mi pin"):
        esperando_dueno[chat_id]="cambiar_pin"
        return ["🔑 Escríbeme tu PIN nuevo, solo números, de 4 a 8 cifras. El anterior dejará de servir."]
    return [menu_dueno()]

# ---------- Flujo principal ----------

def responder(mensaje, chat_id, sender=""):
    original = (mensaje or "").strip()
    msg = normalizar(original)
    nombre = sender if sender and not re.fullmatch(r"[\d+\s-]+", sender) else ""

    # Dueño: cualquier mensaje que lleve el PIN se guarda como menú.
    if pin_actual() and re.search(r"(?<!\d)" + re.escape(pin_actual()) + r"(?!\d)",
                              original):
        registrar_dueno(chat_id)
        resto=re.sub(r"(?<!\d)"+re.escape(pin_actual())+r"(?!\d)","",original).strip(" \n-–—:")
        if not resto or normalizar(resto) in ("pin","dueno","dueño"):
            return ["✅ Te guardé como dueño del bar.\n\n"+menu_dueno()]
        if normalizar(resto).startswith("lista"):
            items=guardar_lista(re.sub(r"(?i)^lista( de canciones)?\s*:?","",resto))
            if items:
                return [f"✅ Lista guardada con {len(items)} canción(es).\n\n"+menu_dueno()]
        return guardar_con_pin(original)

    m = re.match(r"admin\s+(\S+)\s+(\w+)(?:\s+(\S+))?", msg)
    if m:
        if ADMIN_CODE and m.group(1) == ADMIN_CODE:
            return admin(m.group(2), m.group(3) or "")
        return ["🔒 Código admin incorrecto."]

    # Reiniciar el chat en cualquier momento.
    if msg in ("servicios", "inicio", "reiniciar", "volver", "menu principal", "menu del dueno", "0"):
        esperando_opcion[chat_id]=True
        esperando_cancion.pop(chat_id,None)
        esperando_eleccion.pop(chat_id,None)
        esperando_dueno.pop(chat_id,None)
        reserva_en_curso.pop(chat_id,None)
        return [menu_dueno()] if es_dueno(chat_id) else [R["servicios"]]

    # Elección entre las 5 canciones ofrecidas.
    if chat_id in esperando_eleccion and msg in ("1","2","3","4","5"):
        opciones=esperando_eleccion.pop(chat_id)
        elegida=opciones[int(msg)-1]
        texto=(f"mesa {elegida['mesa']} " if elegida.get("mesa") else "") \
            + f"https://www.youtube.com/watch?v={elegida['youtube_id']}"
        return pedir_cancion(texto, chat_id, nombre)

    # Lista predeterminada del dueño.
    if msg.startswith("lista de canciones") or msg=="lista":
        if es_dueno(chat_id):
            resto=re.sub(r"(?i)^lista( de canciones)?\s*:?","",original).strip()
            if resto:
                items=guardar_lista(resto)
                return [f"✅ Lista guardada con {len(items)} canción(es)."] if items else [menu_dueno()]
            esperando_dueno[chat_id]="lista"
            return ["🎵 Mándame las canciones de la lista, una por línea."]
        return ["🔑 Esa opción es del dueño del bar. Primero manda el PIN."]

    # Dueño ya reconocido: menú distinto, sin mensajes de cliente.
    if es_dueno(chat_id) and chat_id not in reserva_en_curso \
            and not esperando_cancion.get(chat_id) \
            and not re.match(r"(?:pedir|pon|poner)\s+", msg) \
            and not youtube_id(original):
        return paso_dueno(chat_id, sender, original)

    # Reserva en curso: el siguiente mensaje es el dato que falta.
    if chat_id in reserva_en_curso:
        return paso_reserva(chat_id, sender, original)

    if re.search(r"\b(reservar|reserva|reservar mesa)\b", msg) and \
            "cancelar" not in msg and "mi reserva" not in msg:
        return paso_reserva(chat_id, sender, original)
    if "mi reserva" in msg:
        mias = [r for r in reservas["lista"]
                if r["chat_id"] == chat_id and r["estado"] != "cancelada"]
        return ["\n".join(texto_reserva(r) for r in mias)] if mias \
            else ["No tienes ninguna reserva. Escribe *reservar*."]
    if "cancelar reserva" in msg or "anular reserva" in msg:
        mias = [r for r in reservas["lista"]
                if r["chat_id"] == chat_id and r["estado"] != "cancelada"]
        for r in mias:
            cambiar_reserva(r["id"], "cancelada")
        return [f"❌ Reserva cancelada: {texto_reserva(mias[-1])}"] if mias \
            else ["No tienes ninguna reserva que cancelar."]

    # Reseñas de Google: petición directa o al terminar de hablar.
    if re.search(r"\b(valorar|valoracion|resena|resenas|calificar|"
                 r"estrellas|opinion)\b", msg):
        resena = texto_resena()
        return [resena] if resena else [
            "⭐ Aún no tengo guardado el enlace de reseñas de Google "
            "del local."]
    if re.search(r"\b(adios|hasta luego|hasta pronto|nos vemos|"
                 r"eso es todo|eso seria todo|nada mas|ya esta)\b", msg) \
            or ("gracias" in msg and len(msg) <= 40
                and not re.search(r"pedir|reserv|carta|precio", msg)):
        esperando_opcion[chat_id] = False
        esperando_cancion[chat_id] = False
        base = R.get("despedida", "¡Gracias por escribirnos! 🍻")
        return [con_resena(base)]

    # Saludo: se analiza y se responde igual.
    saludo = None
    if "buenos dias" in msg:
        saludo = "¡Buenos días!"
    elif "buenas tardes" in msg:
        saludo = "¡Buenas tardes!"
    elif "buenas noches" in msg:
        saludo = "¡Buenas noches!"
    elif re.search(r"\b(hola|buenas|hey)\b", msg):
        saludo = "¡Hola!"
    if saludo and len(msg) < 60 and not re.search(
            r"pedir|precio|cuesta|carta|menu del dia|reserv", msg):
        extra = " Muy bien, gracias. ¿Y tú?" if re.search(
            r"como estas|que tal|como va", msg) else ""
        esperando_opcion[chat_id] = True
        return [f"{saludo}{extra} Soy el asistente del bar. "
                "Escribe *servicios* y te enseño lo que ofrecemos."]
    if re.search(r"como estas|que tal", msg) and len(msg) < 40:
        esperando_opcion[chat_id] = True
        return ["Muy bien, gracias 😊 ¿En qué te ayudo? "
                "Escribe *servicios* para ver lo que ofrecemos."]

    if msg in ("servicios", "opciones", "ayuda", "menu", "que ofreceis",
               "que teneis", "que hay"):
        esperando_opcion[chat_id] = True
        return [R["servicios"]]

    if esperando_opcion.get(chat_id) and msg in ("1", "2", "3", "4", "5"):
        esperando_opcion[chat_id] = False
        if msg == "1":
            esperando_cancion[chat_id] = True
            return [R["pedir_cancion"]]
        if msg == "2":
            return [texto_guardado("carta")]
        if msg == "3":
            return [texto_guardado("menu_dia")]
        if msg == "4":
            return paso_reserva(chat_id, sender, "")
        return [texto_cola()]

    if "menu del dia" in msg:
        return [texto_guardado("menu_dia")]
    if re.search(r"\b(carta|precios)\b", msg):
        return [texto_guardado("carta")]

    # Precio de algo de la carta guardada.
    pregunta_precio = bool(re.search(
        r"precio|cuesta|vale|teneis|tienes|hay |cuanto es", msg))
    if not re.search(r"escuchar|cancion|musica", msg):
        encontrados = buscar_precio(original)
        if encontrados and (pregunta_precio or len(msg.split()) <= 6):
            lineas = [f"• {i['nombre']}: {i['precio']}" for i in encontrados]
            return ["Esto tenemos:\n" + "\n".join(lineas) +
                    "\n\nEscribe *carta* para verla entera."]
        if pregunta_precio:
            if not todos_items():
                return [R.get("sin_carta", "Aún no tengo la carta guardada.")]
            return ["Eso no lo tengo en la carta guardada 😅 "
                    "Escribe *carta* y mira todo lo que hay."]

    if msg in ("cola", "lista", "que suena"):
        return [texto_cola()]
    if msg in ("mi turno", "mi cancion", "turno"):
        return mi_turno(chat_id)
    if msg.startswith("cancelar"):
        return cancelar_canciones(chat_id)
    m = re.match(r"(?:mesa\s*(\d{1,3})\s+)?(?:pedir|pon|poner|"
                 r"quiero escuchar|anade|agrega|!sr|sr)\s+(.+)",
                 original, re.IGNORECASE | re.DOTALL)
    if m:
        esperando_cancion[chat_id] = False
        texto = (f"mesa {m.group(1)} " if m.group(1) else "") + m.group(2)
        return ofrecer_cinco(texto, chat_id, nombre)
    if youtube_id(original):
        esperando_cancion[chat_id] = False
        return pedir_cancion(original, chat_id, nombre)
    if esperando_cancion.get(chat_id):
        esperando_cancion[chat_id] = False
        return ofrecer_cinco(original, chat_id, nombre)
    # Nombre del cantante o palabra suelta (ej. «Bad Bunny»): dar 5 opciones.
    if len(msg.split()) <= 8:
        esperando_opcion[chat_id] = False
        return ofrecer_cinco(original, chat_id, nombre)
    return [R["sin_entender"]]


PANEL = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>Panel del bar</title><meta name="viewport" content="width=device-width">
<style>body{font-family:sans-serif;background:#111;color:#eee;margin:20px}
button{font-size:18px;padding:10px 18px;border-radius:10px;border:0;
background:#e91e63;color:#fff;cursor:pointer;margin:2px}
button.verde{background:#2e7d32}button.gris{background:#444}
a{color:#4fc3f7}li{font-size:19px;margin:8px 0}
iframe{width:100%;max-width:800px;aspect-ratio:16/9;border:0}
#aviso{display:none;background:#e91e63;color:#fff;font-size:26px;
padding:18px;border-radius:12px;text-align:center;margin:12px 0}
#aviso.parpadea{display:block;animation:p .6s infinite alternate}
@keyframes p{from{opacity:1}to{opacity:.35}}</style></head><body>
<h1>🍻 Panel del bar</h1>
<p><button id="sonido" onclick="activarSonido()">🔔 Activar sonido de avisos</button></p>
<div id="aviso"></div>
<h2>📅 Reservas</h2><div id="reservas">Cargando…</div>
<h2>🎵 Música</h2><div id="musica">Cargando…</div>
<p><button onclick="siguiente()">▶ Siguiente canción</button></p>
<script>
const token=new URLSearchParams(location.search).get('token')||'';
let audio=null,ultimaReserva=0,primera=true;
function activarSonido(){audio=new(window.AudioContext||window.webkitAudioContext)();
 pitido();document.getElementById('sonido').textContent='🔔 Sonido activado';
 if(window.Notification&&Notification.permission==='default')Notification.requestPermission();}
function pitido(){if(!audio)return;let t=audio.currentTime;
 [0,.35,.7].forEach(d=>{let o=audio.createOscillator(),g=audio.createGain();
  o.frequency.value=880;g.gain.setValueAtTime(.4,t+d);
  g.gain.exponentialRampToValueAtTime(.01,t+d+.3);
  o.connect(g);g.connect(audio.destination);o.start(t+d);o.stop(t+d+.32);});}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
async function cargar(){const d=await(await fetch('/api/estado')).json();
 const activas=d.reservas.filter(r=>r.estado!=='cancelada');
 const maxId=activas.reduce((a,r)=>Math.max(a,r.id),0);
 if(!primera&&maxId>ultimaReserva){const r=activas.find(x=>x.id===maxId);
  const av=document.getElementById('aviso');
  av.textContent='🔔 ¡Reserva nueva! '+r.nombre+', '+r.personas+' persona(s), '+r.dia+' a las '+r.hora;
  av.className='parpadea';pitido();
  if(window.Notification&&Notification.permission==='granted')
   new Notification('Reserva nueva en el bar',{body:av.textContent});
  setTimeout(()=>{av.className='';av.style.display='none';},30000);}
 ultimaReserva=Math.max(ultimaReserva,maxId);primera=false;
 document.getElementById('reservas').innerHTML=activas.length?
  '<ul>'+activas.slice().reverse().map(r=>'<li>nº '+r.id+' — <b>'+esc(r.nombre)+
   '</b>, '+r.personas+' persona(s), '+esc(r.dia)+' a las '+esc(r.hora)+' — '+
   (r.estado==='confirmada'?'✅ confirmada':'⏳ pendiente')+
   (r.estado==='pendiente'?' <button class="verde" onclick="cambiar('+r.id+',\\'confirmar\\')">Confirmar</button>':'')+
   ' <button class="gris" onclick="cambiar('+r.id+',\\'cancelar\\')">Cancelar</button></li>').join('')+'</ul>'
  :'<p>Sin reservas.</p>';
 let h='';
 if(d.sonando){h+='<h3>▶️ '+esc(d.sonando.titulo)+'</h3>';
  h+=d.sonando.youtube_id?'<iframe src="https://www.youtube.com/embed/'+d.sonando.youtube_id+'?autoplay=1" allow="autoplay" allowfullscreen></iframe>'
   :'<p><a target="_blank" href="'+d.sonando.busqueda_url+'">Buscar y reproducir en YouTube</a></p>';}
 else h+='<h3>Sin canción sonando</h3>';
 h+='<h4>Cola ('+d.cola.length+')</h4><ol>'+d.cola.map(i=>'<li>'+esc(i.titulo)+(i.mesa?' (mesa '+i.mesa+')':'')+'</li>').join('')+'</ol>';
 document.getElementById('musica').innerHTML=h;}
async function siguiente(){await fetch('/siguiente',{method:'POST',headers:{'X-Api-Key':token}});cargar();}
async function cambiar(id,accion){await fetch('/reservas/'+id+'/'+accion,
 {method:'POST',headers:{'X-Api-Key':token}});cargar();}
cargar();setInterval(cargar,3000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-Api-Key")

    def do_GET(self):
        ruta = urllib.parse.urlparse(self.path).path
        if ruta == "/panel":
            cuerpo = PANEL.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)
        elif ruta in ("/cola", "/api/cola", "/api/estado"):
            with lock:
                datos = {"sonando": vista_publica(estado["sonando"]),
                         "cola": [vista_publica(i) for i in estado["cola"]],
                         "abierto": estado["abierto"],
                         "lista_predeterminada": list(
                             menu_guardado.get("lista_predeterminada") or []),
                         "reservas": list(reservas["lista"]),
                         "mesas_total": mesas_total()}
            self._json(200, datos)
        elif ruta == "/reservas":
            self._json(200, {"reservas": list(reservas["lista"]),
                         "mesas_total": mesas_total()})
        else:
            self._json(200, {"ok": True, "servicio": "whatsapp-bar"})

    def do_POST(self):
        ruta = urllib.parse.urlparse(self.path).path
        if ruta == "/reservas":
            try:
                largo = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(largo) or b"{}")
            except Exception:
                data = {}
            def campo(*nombres):
                for n in nombres:
                    if data.get(n) not in (None, ""):
                        return str(data[n]).strip()
                return ""
            datos = {"nombre": campo("nombre", "name", "nombre_completo")[:60],
                     "telefono": campo("telefono", "teléfono", "phone")[:20],
                     "personas": campo("personas", "people", "num_personas"),
                     "dia": campo("dia", "día", "fecha", "date")[:30],
                     "hora": campo("hora", "time")[:10]}
            try:
                datos["personas"] = int(re.search(r"\d+", datos["personas"]).group())
            except Exception:
                datos["personas"] = 0
            if not datos["nombre"] or not datos["dia"] or not datos["hora"] \
                    or not 1 <= datos["personas"] <= 30:
                return self._json(400, {"error": "faltan datos de la reserva",
                                        "reserva": None})
            total = mesas_total()
            if total and mesas_ocupadas(datos["dia"], datos["hora"]) >= total:
                return self._json(409, {"error": "mesas llenas",
                                        "reserva": None})
            r = crear_reserva("bolt", datos["telefono"], datos)
            return self._json(201, {"ok": True, "reserva": r})
        if ruta == "/mesas":
            try:
                largo = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(largo) or b"{}")
                total = int(data.get("total"))
            except Exception:
                return self._json(400, {"error": "falta total"})
            if not 0 <= total <= 500:
                return self._json(400, {"error": "total no válido"})
            with lock:
                menu_guardado.setdefault("config",{})["mesas"] = total
                guardar("menu.json", menu_guardado)
            return self._json(200, {"ok": True, "mesas_total": total})
        if SECRET and self.headers.get("X-Api-Key") != SECRET:
            return self._json(403, {"error": "clave incorrecta"})
        if ruta in ("/siguiente", "/terminada"):
            return self._json(200, {"sonando": avanzar()})
        m = re.fullmatch(r"/reservas/(\d+)/(confirmar|cancelar)", ruta)
        if m:
            r = cambiar_reserva(int(m.group(1)),
                                "confirmada" if m.group(2) == "confirmar"
                                else "cancelada")
            return self._json(200 if r else 404, {"reserva": r})
        try:
            largo = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(largo) or b"{}")
        except Exception:
            data = {}
        query = data.get("query") or {}
        if "senderMessage" in data or "senderMesage" in data:
            # Auto Reply (gratis): {"senderName","senderMessage",...}
            # -> {"data": [{"message": "..."}]}
            sender = str(data.get("senderName") or "")
            textos = responder(data.get("senderMessage")
                               or data.get("senderMesage") or "",
                               sender, sender)
            return self._json(200, {"data": [{"message": t}
                                             for t in textos]})
        sender = str(query.get("sender") or "")
        textos = responder(query.get("message", ""),
                           str(query.get("chatId") or sender), sender)
        self._json(200, {"replies": [{"message": t} for t in textos]})

    def _json(self, codigo, obj):
        cuerpo = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(codigo)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    puerto = int(os.environ.get("PORT", "8792"))
    print(f"Asistente del bar escuchando en el puerto {puerto}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", puerto), Handler).serve_forever()
