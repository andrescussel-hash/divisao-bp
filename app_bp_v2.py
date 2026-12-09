import csv
import io
import re
import unicodedata
import urllib.request
from datetime import datetime
import fitz  # PyMuPDF
import streamlit as st

st.set_page_config(
    page_title="Divisão BP - Cardiologia (v2.0)",
    page_icon="🏥",
    layout="centered",
)

# Planilha oficial: Interconsultas Cardiologia BP (aba Interconsultas)
SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1lCNN8u8WfI45PQ9u6Ij8r_rWYGJN4qEP73OxzH0DaWg"
    "/export?format=csv&gid=0"
)

# Parâmetros clínicos de carga e deslocamento proporcional ao censo do dia
PESO_PACIENTE_PADRAO = 1.0
PESO_ADMISSAO_NOVA = 1.5
PESO_INTERCONSULTA = 1.0

# Custos de deslocamento em minutos reais (convertidos dinamicamente para pacientes)
MINUTOS_MIRANTE = 12.0           # Travessia Paulista <-> Mirante
MINUTOS_TROCA_TORRE = 6.0        # Cada torre adicional visitada no Paulista
MINUTOS_TROCA_ANDAR = 2.0        # Cada andar adicional dentro da mesma torre
JANELA_VISITA_MINUTOS = 150.0    # Referência de turno de evolução (2h30)

MAX_DIF_PACIENTES = 2
MAX_DIF_ADMISSOES = 2

CORES_MEDICOS = [
    (0.84, 0.90, 0.96),  # 1: Azul suave
    (0.95, 0.91, 0.82),  # 2: Bege/Dourado suave
    (0.95, 0.87, 0.82),  # 3: Pêssego suave
    (0.85, 0.93, 0.88),  # 4: Verde menta suave
    (0.89, 0.86, 0.95),  # 5: Lavanda suave
    (0.96, 0.86, 0.88),  # 6: Rosé suave
    (0.83, 0.93, 0.93),  # 7: Água suave
    (0.92, 0.90, 0.85),  # 8: Areia suave
]


def normalizar_texto(txt: str) -> str:
    txt = (txt or "").replace("\xa0", " ").replace("\t", " ")
    nfkd = unicodedata.normalize("NFKD", txt)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def normalizar_nome_comparacao(nome: str) -> str:
    """Remove observações entre parênteses (ex.: '(Januário)') e normaliza espaços/acentos."""
    sem_parenteses = re.sub(r"\([^)]*\)", " ", nome or "")
    norm = normalizar_texto(sem_parenteses)
    return re.sub(r"\s+", " ", norm).strip()


def ja_existe_na_lista(candidato: dict, lista_referencia: list) -> bool:
    """Verifica se o paciente já existe na lista de referência (PDF, CC ou Drive)."""
    na_cand = (candidato.get("atendimento") or "").strip()
    nome_cand = normalizar_nome_comparacao(candidato.get("nome", ""))
    partes_cand = [p for p in nome_cand.split() if len(p) > 2]
    leito_cand = (candidato.get("leito") or "").strip()

    for ref in lista_referencia:
        na_ref = (ref.get("atendimento") or "").strip()
        if na_cand and na_ref and na_cand == na_ref:
            return True

        nome_ref = normalizar_nome_comparacao(ref.get("nome", ""))
        if not nome_cand or not nome_ref:
            continue

        if nome_cand == nome_ref:
            return True

        partes_ref = [p for p in nome_ref.split() if len(p) > 2]
        if len(partes_cand) >= 2 and len(partes_ref) >= 2:
            if partes_cand[0] == partes_ref[0] and partes_cand[-1] == partes_ref[-1]:
                return True

        leito_ref = (ref.get("leito") or "").strip()
        if leito_cand and leito_ref and leito_cand == leito_ref:
            if partes_cand and partes_ref and partes_cand[0] == partes_ref[0]:
                return True

    return False


def normalizar_data_ddmmaaaa(data_str: str) -> str:
    s = (data_str or "").strip()
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", s)
    if not m:
        return s
    dia, mes, ano = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if ano < 100:
        ano += 2000
    return f"{dia:02d}/{mes:02d}/{ano:04d}"


def parse_data_dt(data_str: str):
    s = normalizar_data_ddmmaaaa(data_str)
    try:
        return datetime.strptime(s, "%d/%m/%Y")
    except Exception:
        return None


def deve_visitar_hoje_por_frequencia(freq_texto: str, dt_referencia: datetime):
    """
    Avalia o campo 'Frequencia de visitas' (ex.: 'segundas e quintas', 'apenas na segunda',
    'pular fim de semana', 'dias uteis').
    """
    norm = normalizar_texto(freq_texto)
    if not norm:
        return True, None

    weekday_hoje = dt_referencia.weekday()  # 0=Seg, 1=Ter, 2=Qua, 3=Qui, 4=Sex, 5=Sab, 6=Dom
    nomes_dias = ["segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo"]

    if re.search(r"\b(dias?\s+uteis|pular\s+(?:o\s+)?fim\s+de\s+semana|sem\s+fim\s+de\s+semana|seg\s*a\s*sex)\b", norm):
        if weekday_hoje in (5, 6):
            return False, f"frequência '{freq_texto.strip()}' (hoje é {nomes_dias[weekday_hoje]})"
        return True, None

    mapa_dias = [
        (0, r"\bseg(?:unda)?s?(?:-feira)?\b"),
        (1, r"\bter(?:ca)?s?(?:-feira)?\b"),
        (2, r"\bqua(?:rta)?s?(?:-feira)?\b"),
        (3, r"\bqui(?:nta)?s?(?:-feira)?\b"),
        (4, r"\bsex(?:ta)?s?(?:-feira)?\b"),
        (5, r"\bsab(?:ado)?s?\b"),
        (6, r"\bdom(?:ingo)?s?\b"),
    ]

    dias_encontrados = set()
    for idx_dia, padrao in mapa_dias:
        if re.search(padrao, norm):
            dias_encontrados.add(idx_dia)

    if re.search(r"\b(fim\s+de\s+semana|fds)\b", norm) and "pular" not in norm and "sem" not in norm:
        dias_encontrados.update({5, 6})

    if dias_encontrados:
        if weekday_hoje not in dias_encontrados:
            return False, f"frequência '{freq_texto.strip()}' (hoje é {nomes_dias[weekday_hoje]})"

    return True, None


def formatar_leito_exibicao(leito_raw: str) -> str:
    s = re.sub(r"[-\s]+", " ", (leito_raw or "").replace("\xa0", " ").strip().upper())
    m_full = re.match(r"^([1-7]\d{3})\s+(\d{1,2})$", s)
    if m_full:
        return f"{m_full.group(1)} {int(m_full.group(2)):02d}"
    m_quarto = re.match(r"^([1-7]\d{3})$", s)
    if m_quarto:
        return f"{m_quarto.group(1)} 01"
    return s


def extrair_leito_texto(texto: str):
    texto_clean = texto.replace("\xa0", " ").replace("\t", " ")
    norm = normalizar_texto(texto_clean)

    m_esp = re.search(
        r"\b(PREXA[-\s]*\d*|UTI\s*1A[-\s]*\d*|UTIE[-\s]*\d*|UTI\s*1S[-\s]*\d*|1S[-\s]*\d+|2S[-\s]*\d+|UIH\d*[-\s]*\d+|ISOL[-\s]*\d+)\b",
        texto_clean,
        re.IGNORECASE,
    )
    if m_esp:
        return re.sub(r"[-\s]+", " ", m_esp.group(1).upper()).strip()

    if re.search(r"\b(hemo|hemodinamica)\b", norm) or re.search(r"\b2\s*[ºo°]?\s*subsolo\b", norm):
        return "HEMO 2S"

    if re.search(r"\b1\s*[ºo°]?\s*subsolo\b", norm) or re.search(r"\b(?:ps|pronto[\s-]*socorro)\b", norm):
        return "1S (PS)"

    if re.search(r"\bsubsolo\b", norm):
        return "2S"

    sem_atend = re.sub(r"\d{5,}", " ", texto_clean)
    sem_torre_txt = re.sub(r"\btorre\s*[1-7]\b", " ", sem_atend, flags=re.IGNORECASE)
    m_leito = re.search(r"\b([1-7]\d{3})(?:[-\s]+(\d{1,2}))?\b", sem_torre_txt)
    if m_leito:
        quarto = m_leito.group(1)
        leito = m_leito.group(2) or "01"
        return f"{quarto} {int(leito):02d}"

    return None


def chave_localizacao(leito: str):
    leito_clean = re.sub(r"[-\s]+", " ", (leito or "").replace("\xa0", " ").strip().upper())
    norm = normalizar_texto(leito_clean)

    if (
        leito_clean.startswith("1S")
        or leito_clean.startswith("UTI 1S")
        or leito_clean.startswith("UTI1S")
        or leito_clean.startswith("UTIE")
    ):
        num = int(re.sub(r"\D", "", re.sub(r"^(?:UTIE|UTI\s*1S|1S)", "", leito_clean)) or 0)
        return (1, 5, -1, num, 0)

    if leito_clean.startswith("UTI 1A") or leito_clean.startswith("UTI1A"):
        num = int(re.sub(r"\D", "", re.sub(r"^UTI\s*1A", "", leito_clean)) or 0)
        return (1, 1, 1, num, 0)

    if leito_clean.startswith("ISOL"):
        num = int(re.sub(r"\D", "", leito_clean) or 0)
        return (1, 1, 6, 50 + num, 0)

    if (
        "PREXA" in leito_clean
        or leito_clean.startswith("2S")
        or re.search(r"\b(hemo|hemodinamica)\b", norm)
    ):
        num = int(re.sub(r"\D", "", re.sub(r"^2S", "", leito_clean)) or 0)
        return (1, 4, -2, num, 0)

    if leito_clean.startswith("UIH"):
        nums = re.findall(r"\d+", leito_clean)
        unidade = int(nums[0]) if len(nums) >= 1 else 1
        leito_num = int(nums[1]) if len(nums) >= 2 else 0
        return (1, 5, 0, 100 * unidade + leito_num, 0)

    m = re.match(r"^(\d)(\d)(\d{2})(?:[-\s]+(\d+))?$", leito_clean)
    if m:
        torre = int(m.group(1))
        andar = int(m.group(2))
        quarto = int(m.group(3))
        subleito = int(m.group(4) or 1)
        predio = 2 if torre in (6, 7) else 1
        return (predio, torre, andar, quarto, subleito)

    return (99, 99, 99, 99, 99)


@st.cache_data(ttl=45)
def carregar_planilha_drive_csv():
    """
    Lê a planilha 'Interconsultas Cardiologia BP' diretamente do Google Drive.
    Aplica deduplicação interna (por NA, PRT ou nome) mantendo a entrada mais recente.
    """
    req = urllib.request.Request(SHEET_CSV_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=12) as resp:
        conteudo = resp.read().decode("utf-8-sig")

    leitor = csv.reader(io.StringIO(conteudo))
    linhas = list(leitor)

    idx_cab = None
    for idx, row in enumerate(linhas):
        row_norm = [normalizar_texto(c) for c in row]
        if "leito" in row_norm and "nome" in row_norm and "ativo" in row_norm:
            idx_cab = idx
            break

    if idx_cab is None:
        return [], [], "Cabeçalho (Leito, Nome, Ativo) não localizado na planilha."

    headers = [normalizar_texto(h) for h in linhas[idx_cab]]

    def col_idx(alvo):
        for i, h in enumerate(headers):
            if h == alvo:
                return i
        return -1

    i_leito = col_idx("leito")
    i_nome = col_idx("nome")
    i_na = col_idx("na")
    i_prt = col_idx("prt")
    i_freq = col_idx("frequencia de visitas")
    i_ativo = col_idx("ativo")
    i_tipo = col_idx("tipo")
    i_pedido = col_idx("data do pedido")

    brutos = []
    for row in linhas[idx_cab + 1 :]:
        if len(row) <= max(i_leito, i_nome, i_ativo):
            continue
        ativo_val = normalizar_texto(row[i_ativo])
        if ativo_val != "sim":
            continue

        nome = row[i_nome].strip()
        leito_raw = row[i_leito].strip()
        if not nome or not leito_raw:
            continue

        na_val = row[i_na].strip() if i_na >= 0 and len(row) > i_na else ""
        prt_val = row[i_prt].strip() if i_prt >= 0 and len(row) > i_prt else ""
        freq_val = row[i_freq].strip() if i_freq >= 0 and len(row) > i_freq else ""
        tipo_raw = row[i_tipo].strip() if i_tipo >= 0 and len(row) > i_tipo else ""
        data_ped = normalizar_data_ddmmaaaa(row[i_pedido]) if i_pedido >= 0 and len(row) > i_pedido else ""

        tipo_norm = normalizar_texto(tipo_raw)
        if "convenio" in tipo_norm or "propria" in tipo_norm:
            etiquetas = ["convênio"]
            origem = "CONV"
        else:
            etiquetas = ["interconsulta"]
            origem = "IC"

        leito_fmt = formatar_leito_exibicao(leito_raw)
        brutos.append({
            "origem": origem,
            "etiquetas": etiquetas,
            "nome": nome,
            "atendimento": na_val,
            "prt": prt_val,
            "frequencia": freq_val,
            "admissao": data_ped,
            "leito": leito_fmt,
            "loc_key": chave_localizacao(leito_fmt),
            "peso": PESO_INTERCONSULTA,
            "novo": False,
            "medico_fixo": None,
            "excluido": False,
        })

    vistos_na = set()
    vistos_prt = set()
    vistos_nome = set()
    ativos_dedup = []
    duplicatas_removidas = []

    for item in reversed(brutos):
        na_k = item["atendimento"].strip()
        prt_k = item["prt"].strip()
        nome_k = normalizar_nome_comparacao(item["nome"])

        eh_dup = (
            (na_k and na_k in vistos_na)
            or (prt_k and prt_k in vistos_prt)
            or (nome_k and nome_k in vistos_nome)
        )
        if eh_dup:
            duplicatas_removidas.append(f"{item['nome']} ({item['leito']})")
            continue

        if na_k:
            vistos_na.add(na_k)
        if prt_k:
            vistos_prt.add(prt_k)
        if nome_k:
            vistos_nome.add(nome_k)
        ativos_dedup.append(item)

    ativos_dedup.reverse()
    duplicatas_removidas.reverse()
    return ativos_dedup, duplicatas_removidas, None


def interpretar_texto_livre_pacientes(linhas, prefixo_strip_regex=None, etiqueta_padrao="interconsulta"):
    torre_contexto = None
    resultado = []

    for linha in linhas:
        limpa = re.sub(r"[\U00010000-\U0010ffff\u200d\ufe0f\u20e3]", "", linha).replace("\xa0", " ").replace("\t", " ").strip()
        if prefixo_strip_regex:
            limpa = re.sub(prefixo_strip_regex, "", limpa, flags=re.IGNORECASE).strip()
        norm = normalizar_texto(limpa)

        if "mirante" in norm and len(norm) <= 30:
            torre_contexto = 6
            continue

        m_torre_isolada = re.fullmatch(r"(?:torre\s*)?([1-7])[\s\-:.)]*", norm)
        if m_torre_isolada:
            torre_contexto = int(m_torre_isolada.group(1))
            continue

        if "sem pacientes" in norm or len(limpa) < 3:
            continue

        torre_linha = torre_contexto
        if "mirante" in norm:
            torre_linha = 6
        m_pref = re.search(r"\[?\btorre\s*([1-7])\b\]?", norm)
        if m_pref:
            torre_linha = int(m_pref.group(1))

        leito_detectado = extrair_leito_texto(limpa)
        m_na = re.search(r"\b(\d{6,})\b", limpa)
        na_detectado = m_na.group(1) if m_na else ""

        nome_limpo = re.sub(r"\b\d{6,}\b", " ", limpa)
        if leito_detectado:
            nome_limpo = re.sub(re.escape(leito_detectado).replace(r"\ ", r"[-\s]+"), " ", nome_limpo, flags=re.IGNORECASE)
        nome_limpo = re.sub(r"\[?\b(?:mirante|torre\s*[1-7])\b\]?", " ", nome_limpo, flags=re.IGNORECASE)
        nome_limpo = re.sub(r"\s+", " ", nome_limpo).strip(" .:-–—>")
        if not nome_limpo:
            nome_limpo = limpa

        if leito_detectado:
            loc_key = chave_localizacao(leito_detectado)
            descricao_loc = f"Leito {leito_detectado}"
        elif torre_linha == 4:
            loc_key = (1, 4, -2, 0, 0)
            leito_detectado = "2S"
            descricao_loc = "Torre 4 (2º Subsolo)"
        elif torre_linha:
            predio = 2 if torre_linha in (6, 7) else 1
            loc_key = (predio, int(torre_linha), 0, 50, 1)
            leito_detectado = "Mirante" if predio == 2 else f"T{torre_linha}"
            descricao_loc = "Mirante" if predio == 2 else f"Torre {torre_linha}"
        else:
            loc_key = (99, 99, 99, 99, 99)
            descricao_loc = "Sem localização informada"

        resultado.append({
            "nome": nome_limpo,
            "atendimento": na_detectado,
            "leito": leito_detectado or "",
            "loc_key": loc_key,
            "descricao_loc": descricao_loc,
            "etiquetas": [etiqueta_padrao] if etiqueta_padrao else [],
        })

    return resultado


def calcular_custo_deslocamento_grupo(lista_loc_keys, media_pacs_dia=8.0):
    validas = [lk for lk in lista_loc_keys if lk[0] in (1, 2)]
    if not validas:
        return 0.0

    minutos = 0.0
    predios = {lk[0] for lk in validas}
    if 2 in predios:
        minutos += MINUTOS_MIRANTE

    torres_reais_paulista = {lk[1] for lk in validas if lk[0] == 1 and lk[1] != 4}
    tem_torre_4_subsolo = any(lk[0] == 1 and lk[1] == 4 for lk in validas)

    if tem_torre_4_subsolo and not (3 in torres_reais_paulista or 5 in torres_reais_paulista):
        torres_efetivas = len(torres_reais_paulista) + 1
    else:
        torres_efetivas = len(torres_reais_paulista)

    if torres_efetivas > 1:
        minutos += (torres_efetivas - 1) * MINUTOS_TROCA_TORRE

    andares_reais = {(lk[0], lk[1], lk[2]) for lk in validas if lk[2] >= -2}
    if andares_reais:
        num_eixos = len({(lk[0], lk[1]) for lk in andares_reais})
        andares_extras = max(0, len(andares_reais) - num_eixos)
        minutos += andares_extras * MINUTOS_TROCA_ANDAR

    media_segura = max(4.0, min(16.0, float(media_pacs_dia)))
    minutos_por_paciente = JANELA_VISITA_MINUTOS / media_segura
    return round(minutos / minutos_por_paciente, 2)


def calcular_carga_total_medico(grupo_pacientes, media_pacs_dia=8.0):
    peso_pacs = sum(p["peso"] for p in grupo_pacientes)
    custo_desloc = calcular_custo_deslocamento_grupo(
        [p["loc_key"] for p in grupo_pacientes],
        media_pacs_dia=media_pacs_dia,
    )
    return peso_pacs + custo_desloc


def contar_admissoes_grupo(grupo_pacientes):
    return sum(1 for p in grupo_pacientes if p.get("novo") or p.get("origem") == "ADM")


def leito_compacto_prefixo(leito_norm: str, prefixos: tuple) -> bool:
    return any(leito_norm.startswith(p) for p in prefixos)


def _casar_setor_ou_localizacao(termo_norm: str, item: dict) -> bool:
    lk = item["loc_key"]
    leito_norm = normalizar_texto(item.get("leito", "")).replace(" ", "")
    termo_compacto = termo_norm.replace(" ", "").replace("-", "")

    if termo_norm in ("mirante", "torre 6", "torre 7", "t6", "t7") or termo_compacto in ("torre6", "torre7"):
        return lk[0] == 2 or item.get("torre") in (6, 7)

    if termo_norm in ("prexa", "hemo", "hemodinamica", "torre 4", "t4", "2s", "2 subsolo", "2o subsolo", "subsolo") or termo_compacto in ("torre4", "2osubsolo", "2subsolo"):
        return lk[0] == 1 and lk[1] == 4

    if termo_norm in ("utie", "uti 1s", "uti1s", "1s", "1 subsolo", "1o subsolo", "ps") or termo_compacto in ("uti1s", "1osubsolo", "1subsolo"):
        return (lk[0] == 1 and lk[1] == 5 and lk[2] == -1) or leito_compacto_prefixo(leito_norm, ("utie", "uti1s", "1s"))

    if termo_compacto in ("uti1a",):
        return leito_norm.startswith("uti1a")

    if termo_compacto in ("isol", "uti1600"):
        return leito_norm.startswith("isol")

    if termo_compacto in ("uih",):
        return leito_norm.startswith("uih")

    m_torre = re.fullmatch(r"(?:torre|t)\s*([1-7])", termo_norm)
    if m_torre:
        t_num = int(m_torre.group(1))
        if t_num in (6, 7):
            return lk[0] == 2 or item.get("torre") in (6, 7)
        return (lk[0] == 1 and lk[1] == t_num) or item.get("torre") == t_num

    if re.fullmatch(r"[1-7]\d00", termo_compacto):
        torre_alvo = int(termo_compacto[0])
        andar_alvo = int(termo_compacto[1])
        predio_alvo = 2 if torre_alvo in (6, 7) else 1
        return lk[:3] == (predio_alvo, torre_alvo, andar_alvo)

    return False


def _analisar_componente_peculiaridade(termo: str):
    termo_clean = re.sub(r"\s+", " ", termo.replace("\t", " ")).strip(" .:-–—>")
    if not termo_clean:
        return None, None, ""

    m_na = re.search(r"\b(\d{6,})\b", termo_clean)
    na_detectado = m_na.group(1) if m_na else None
    sem_na = re.sub(r"\b\d{6,}\b", " ", termo_clean).strip(" .:-–—>")
    sem_na = re.sub(r"\s+", " ", sem_na)

    leito_detectado = None
    nome_parte = sem_na

    m_leito_ini = re.match(
        r"^((?:PREXA|UTI\s*1A|UTIE|UTI\s*1S|1S|2S|UIH\d*|ISOL)[-\s]*\d+|[1-7]\d{3}(?:[-\s]+\d{1,2})?)\b(?:[\s\-:]+(.*))?$",
        sem_na,
        re.IGNORECASE,
    )
    if m_leito_ini:
        leito_detectado = re.sub(r"[-\s]+", " ", m_leito_ini.group(1)).strip()
        nome_parte = (m_leito_ini.group(2) or "").strip(" .:-–—>")
    else:
        m_leito_fim = re.match(
            r"^(.+?)[\s\-:]+((?:PREXA|UTI\s*1A|UTIE|UTI\s*1S|1S|2S|UIH\d*|ISOL)[-\s]*\d+|[1-7]\d{3}(?:[-\s]+\d{1,2})?)$",
            sem_na,
            re.IGNORECASE,
        )
        if m_leito_fim:
            nome_parte = m_leito_fim.group(1).strip(" .:-–—>")
            leito_detectado = re.sub(r"[-\s]+", " ", m_leito_fim.group(2)).strip()

    return na_detectado, leito_detectado, nome_parte


def _casar_leito_item(leito_busca: str, item: dict) -> bool:
    leito_norm = normalizar_texto(item.get("leito", "")).replace(" ", "")
    nome_norm_compacto = normalizar_texto(item["nome"]).replace(" ", "").replace("-", "")
    busca_compacta = normalizar_texto(leito_busca).replace(" ", "").replace("-", "")
    if not busca_compacta:
        return False
    return (busca_compacta in leito_norm) or (busca_compacta in nome_norm_compacto)


def aplicar_peculiaridades_globais(todos_itens, peculiaridades, num_medicos):
    avisos = []
    grupos_juntos = []

    modo_contexto = None
    med_contexto = None
    grupo_juntos_atual = None

    for linha in peculiaridades:
        norm_linha = normalizar_texto(linha)

        eh_exclusao_linha = bool(re.search(r"\b(excluir|exclui|exclua|tirar|tira|tire|remover|remove|remova|alta|obito|ignorar|ignore|retirar|retire)\b", norm_linha))
        eh_juntos_linha = bool(re.search(r"\b(mesmo\s+medico|mesma\s+equipe|juntos|juntar|agrupar)\b", norm_linha))
        m_med = re.search(r"\b(?:m|med|medico|médico)\s*(\d+)\b", linha, re.IGNORECASE)

        if eh_juntos_linha and not m_med:
            modo_contexto = "JUNTOS"
            med_contexto = None
            grupo_juntos_atual = []
            grupos_juntos.append(grupo_juntos_atual)
        elif eh_exclusao_linha:
            modo_contexto = "EXCLUIR"
            med_contexto = None
            grupo_juntos_atual = None
        elif m_med:
            med_num = int(m_med.group(1))
            if med_num < 1 or med_num > num_medicos:
                avisos.append(f"Médico {med_num} fora do intervalo (1 a {num_medicos}) em: '{linha}'")
                continue
            modo_contexto = "FIXAR"
            med_contexto = med_num
            grupo_juntos_atual = None

        if not modo_contexto:
            avisos.append(f"Não identifiquei qual médico ou ação na regra: '{linha}'")
            continue

        resto = re.sub(r"\b(?:m|med|medico|médico)\s*\d+\b", " ", linha, flags=re.IGNORECASE)
        resto = re.sub(
            r"\b(?:excluir|exclui|exclua|tirar|tira|tire|remover|remove|remova|alta|óbito|obito|ignorar|ignore|retirar|retire|deixar|colocar|ficar|manter|juntos|juntar|agrupar|mesmo|mesma|equipe|com|para|no|na|nos|nas|o|a|os|as|paciente|pacientes|leito|leitos|localizacao|localização|setor|pq|porque|ele|ela|quer|ver|esse|essa|esses|essas|em|lista|ic|interconsulta|admissao|admissão|na)\b",
            " ",
            resto,
            flags=re.IGNORECASE,
        )
        termos_brutos = [t.strip(" .:-–—>") for t in re.split(r"[,;/]|\s+e\s+", resto) if t.strip(" .:-–—>")]

        if not termos_brutos:
            continue

        eh_exclusao = (modo_contexto == "EXCLUIR")
        eh_juntos = (modo_contexto == "JUNTOS")
        med_num = med_contexto

        for termo_bruto in termos_brutos:
            na_busca, leito_busca, nome_busca = _analisar_componente_peculiaridade(termo_bruto)
            candidatos_ativos = [it for it in todos_itens if not it.get("excluido")]
            selecionados = []

            if na_busca:
                selecionados = [
                    it for it in candidatos_ativos
                    if na_busca in it.get("atendimento", "") or na_busca in it.get("nome", "")
                ]

            if not selecionados and nome_busca:
                nome_busca_norm = normalizar_texto(nome_busca)
                setor_matches = [it for it in candidatos_ativos if _casar_setor_ou_localizacao(nome_busca_norm, it)]
                if setor_matches:
                    selecionados = setor_matches
                elif len(nome_busca_norm) >= 3:
                    nome_matches = [it for it in candidatos_ativos if nome_busca_norm in normalizar_texto(it["nome"])]
                    if len(nome_matches) > 1 and leito_busca:
                        desempate = [it for it in nome_matches if _casar_leito_item(leito_busca, it)]
                        selecionados = desempate if desempate else nome_matches
                    else:
                        selecionados = nome_matches

            if not selecionados and not na_busca and not nome_busca and leito_busca:
                leito_busca_norm = normalizar_texto(leito_busca)
                setor_matches = [it for it in candidatos_ativos if _casar_setor_ou_localizacao(leito_busca_norm, it)]
                if setor_matches:
                    selecionados = setor_matches
                else:
                    selecionados = [it for it in candidatos_ativos if _casar_leito_item(leito_busca, it)]

            encontrados = []
            for item in selecionados:
                if eh_exclusao:
                    item["excluido"] = True
                elif eh_juntos and grupo_juntos_atual is not None:
                    if item not in grupo_juntos_atual:
                        grupo_juntos_atual.append(item)
                else:
                    item["medico_fixo"] = med_num

                leito_lbl = f" ({item['leito']})" if item.get("leito") else ""
                desc = f"{item['nome']}{leito_lbl}"
                if desc not in encontrados:
                    encontrados.append(desc)

            if encontrados:
                if eh_exclusao:
                    avisos.append(f"Excluído: {', '.join(encontrados)}")
                elif eh_juntos:
                    avisos.append(f"Agrupados juntos: {', '.join(encontrados)}")
                else:
                    avisos.append(f"Fixado no Nº {med_num}: {', '.join(encontrados)}")
            else:
                alvo_lbl = "exclusão" if eh_exclusao else ("agrupamento" if eh_juntos else f"regra Nº {med_num}")
                avisos.append(f"Aviso: nenhum paciente/setor encontrado para '{termo_bruto}' ({alvo_lbl})")

    return avisos, grupos_juntos


def particionar_blocos_continuos_dp(
    itens_livres,
    fixos_por_medico,
    k,
    peso_extra_global=0.0,
    qtd_extra_global=0,
):
    n = len(itens_livres)
    if n == 0:
        return [[] for _ in range(k)]

    pesos = [item["peso"] for item in itens_livres]
    prefixo_peso = [0.0] * (n + 1)
    for i in range(n):
        prefixo_peso[i + 1] = prefixo_peso[i] + pesos[i]

    peso_fixo_total = sum(sum(p["peso"] for p in g) for g in fixos_por_medico)
    qtd_fixa_total = sum(len(g) for g in fixos_por_medico)

    qtd_media = (n + qtd_fixa_total + qtd_extra_global) / k
    min_por_pac = JANELA_VISITA_MINUTOS / max(4.0, min(16.0, qtd_media))
    desloc_mirante_est = (MINUTOS_MIRANTE / min_por_pac) if any(x["loc_key"][0] == 2 for x in itens_livres) else 0.0
    custo_desloc_estimado = (k - 1) * (4.0 / min_por_pac) + desloc_mirante_est
    carga_ideal = (prefixo_peso[n] + peso_fixo_total + peso_extra_global + custo_desloc_estimado) / k

    dp = [[float("inf")] * (n + 1) for _ in range(k + 1)]
    corte = [[0] * (n + 1) for _ in range(k + 1)]
    dp[0][0] = 0.0

    for j in range(1, k + 1):
        fixos_med = fixos_por_medico[j - 1]
        peso_fixo_med = sum(p["peso"] for p in fixos_med)
        qtd_fixa_med = len(fixos_med)
        locs_fixas_med = [p["loc_key"] for p in fixos_med]

        for i in range(0, n + 1):
            for p in range(0, i + 1):
                if dp[j - 1][p] == float("inf"):
                    continue

                if i == p and not fixos_med and n >= k:
                    continue

                bloco = itens_livres[p:i]
                soma_pacientes = prefixo_peso[i] - prefixo_peso[p]
                qtd_pacs_med = qtd_fixa_med + (i - p)

                locs_bloco = locs_fixas_med + [x["loc_key"] for x in bloco]
                custo_desloc = calcular_custo_deslocamento_grupo(locs_bloco, media_pacs_dia=qtd_media)
                carga_total_med = peso_fixo_med + soma_pacientes + custo_desloc

                penalidade_corte_andar = 0.0
                if p > 0 and i > p:
                    loc_ant = itens_livres[p - 1]["loc_key"]
                    loc_ini = itens_livres[p]["loc_key"]
                    if loc_ant[:3] == loc_ini[:3]:
                        penalidade_corte_andar = 0.25
                    if loc_ant[0] == 2 and loc_ini[0] == 2:
                        penalidade_corte_andar += 200.0

                desvio_qtd = abs(qtd_pacs_med - qtd_media)
                penalidade_limite_qtd = ((desvio_qtd - 1.05) ** 2) * 400.0 if desvio_qtd > 1.05 else 0.0

                custo = (
                    dp[j - 1][p]
                    + ((carga_total_med - carga_ideal) ** 2) * 2.0
                    + penalidade_corte_andar
                    + penalidade_limite_qtd
                )
                if custo < dp[j][i]:
                    dp[j][i] = custo
                    corte[j][i] = p

    grupos = []
    idx = n
    for j in range(k, 0, -1):
        prev = corte[j][idx]
        grupos.append(itens_livres[prev:idx])
        idx = prev
    grupos.reverse()
    return grupos


def escolher_medico_admissao(item, grupos_finais, media_pacs_dia=8.0):
    if item.get("medico_fixo") is not None:
        return item["medico_fixo"] - 1

    loc_ic = item["loc_key"]
    menor_qtd = min(len(g) for g in grupos_finais) if grupos_finais else 0
    menor_adm = min(contar_admissoes_grupo(g) for g in grupos_finais) if grupos_finais else 0

    def tem_mirante(g):
        return any(p["loc_key"][0] == 2 for p in g)

    sem_mirante = [i for i, g in enumerate(grupos_finais) if not tem_mirante(g)]
    pool = sem_mirante if sem_mirante else list(range(len(grupos_finais)))

    elegiveis = [
        i for i in pool
        if (contar_admissoes_grupo(grupos_finais[i]) + 1 - menor_adm) <= MAX_DIF_ADMISSOES
        and (len(grupos_finais[i]) + 1 - menor_qtd) <= MAX_DIF_PACIENTES
    ]
    if not elegiveis:
        elegiveis = [
            i for i in pool
            if (contar_admissoes_grupo(grupos_finais[i]) + 1 - menor_adm) <= MAX_DIF_ADMISSOES
        ] or pool

    min_adm_eleg = min(contar_admissoes_grupo(grupos_finais[i]) for i in elegiveis)
    candidatos = [i for i in elegiveis if contar_admissoes_grupo(grupos_finais[i]) <= min_adm_eleg]

    def score(i):
        return (
            round(calcular_carga_total_medico(grupos_finais[i], media_pacs_dia=media_pacs_dia), 2),
            len(grupos_finais[i]),
        )

    if loc_ic[0] == 1:
        predio_ic, eixo_torre, andar_ic, _, _ = loc_ic
        mesmo_andar = [
            i for i in candidatos
            if any(p["loc_key"][:3] == (predio_ic, eixo_torre, andar_ic) for p in grupos_finais[i])
        ]
        if mesmo_andar:
            return min(mesmo_andar, key=score)

        mesma_torre = [
            i for i in candidatos
            if any(p["loc_key"][:2] == (predio_ic, eixo_torre) for p in grupos_finais[i])
        ]
        if mesma_torre:
            return min(mesma_torre, key=score)

    return min(candidatos, key=score)


def resolver_grupos_juntos(grupos_juntos, grupos_finais, media_pacs_dia=8.0):
    for grupo in grupos_juntos:
        ativos = [it for it in grupo if not it.get("excluido")]
        if len(ativos) < 2:
            continue

        med_escolhido = None
        for it in ativos:
            if it.get("medico_fixo") is not None:
                med_escolhido = it["medico_fixo"] - 1
                break
        if med_escolhido is None:
            for it in ativos:
                for idx_m, g in enumerate(grupos_finais):
                    if it in g:
                        med_escolhido = idx_m
                        break
                if med_escolhido is not None:
                    break
        if med_escolhido is None:
            med_escolhido = min(
                range(len(grupos_finais)),
                key=lambda i: calcular_carga_total_medico(grupos_finais[i], media_pacs_dia=media_pacs_dia),
            )

        for it in ativos:
            for g in grupos_finais:
                if it in g:
                    g.remove(it)
            grupos_finais[med_escolhido].append(it)
            it["medico"] = med_escolhido + 1
            it["medico_fixo"] = med_escolhido + 1


def rebalancear_fronteiras_finais(grupos_finais, media_pacs_dia=8.0):
    k = len(grupos_finais)
    if k < 2:
        return

    def objetivo_global():
        cargas = [calcular_carga_total_medico(g, media_pacs_dia=media_pacs_dia) for g in grupos_finais]
        media = sum(cargas) / k
        variancia = sum((c - media) ** 2 for c in cargas)
        amplitude = max(cargas) - min(cargas)

        qtds = [len(g) for g in grupos_finais]
        excesso_dif_qtd = max(0, (max(qtds) - min(qtds)) - MAX_DIF_PACIENTES)
        penal_limite_qtd = (excesso_dif_qtd ** 2) * 5000.0

        adms = [contar_admissoes_grupo(g) for g in grupos_finais]
        excesso_dif_adm = max(0, (max(adms) - min(adms)) - MAX_DIF_ADMISSOES)
        penal_limite_adm = (excesso_dif_adm ** 2) * 5000.0

        medicos_mirante = sum(1 for g in grupos_finais if any(p["loc_key"][0] == 2 for p in g))
        penal_mirante = max(0, medicos_mirante - 1) * 200.0

        penal_adm_mirante = sum(
            contar_admissoes_grupo(g) * 150.0 for g in grupos_finais if any(p["loc_key"][0] == 2 for p in g)
        )

        return variancia + 0.5 * (amplitude ** 2) + penal_limite_qtd + penal_limite_adm + penal_mirante + penal_adm_mirante

    for _ in range(100):
        melhor_obj = objetivo_global()
        melhor_acao = None

        for b in range(1, k):
            for a in range(0, b):
                movidos = []
                valido = True
                for step in range(b, a, -1):
                    moveis = [
                        p for p in grupos_finais[step]
                        if not p.get("novo") and p.get("medico_fixo") is None
                    ]
                    if len(moveis) <= 1:
                        valido = False
                        break
                    cand = moveis[0]
                    grupos_finais[step].remove(cand)
                    grupos_finais[step - 1].append(cand)
                    cand["medico"] = step
                    movidos.append((step, cand))

                if valido:
                    obj = objetivo_global()
                    if obj < melhor_obj - 0.02:
                        melhor_obj = obj
                        melhor_acao = ("esq", a, b)

                for step, cand in reversed(movidos):
                    grupos_finais[step - 1].remove(cand)
                    grupos_finais[step].insert(0, cand)
                    cand["medico"] = step + 1

        for a in range(0, k - 1):
            for b in range(a + 1, k):
                movidos = []
                valido = True
                for step in range(a, b):
                    moveis = [
                        p for p in grupos_finais[step]
                        if not p.get("novo") and p.get("medico_fixo") is None
                    ]
                    if len(moveis) <= 1:
                        valido = False
                        break
                    cand = moveis[-1]
                    grupos_finais[step].remove(cand)
                    grupos_finais[step + 1].insert(0, cand)
                    cand["medico"] = step + 2
                    movidos.append((step, cand))

                if valido:
                    obj = objetivo_global()
                    if obj < melhor_obj - 0.02:
                        melhor_obj = obj
                        melhor_acao = ("dir", a, b)

                for step, cand in reversed(movidos):
                    grupos_finais[step + 1].remove(cand)
                    grupos_finais[step].append(cand)
                    cand["medico"] = step + 1

        if not melhor_acao:
            break

        tipo, a, b = melhor_acao
        if tipo == "esq":
            for step in range(b, a, -1):
                moveis = [
                    p for p in grupos_finais[step]
                    if not p.get("novo") and p.get("medico_fixo") is None
                ]
                cand = moveis[0]
                grupos_finais[step].remove(cand)
                grupos_finais[step - 1].append(cand)
                cand["medico"] = step
        else:
            for step in range(a, b):
                moveis = [
                    p for p in grupos_finais[step]
                    if not p.get("novo") and p.get("medico_fixo") is None
                ]
                cand = moveis[-1]
                grupos_finais[step].remove(cand)
                grupos_finais[step + 1].insert(0, cand)
                cand["medico"] = step + 2


def extrair_dados_pdf(doc):
    page = doc[0]
    palavras = page.get_text("words")
    texto_completo = page.get_text("text")

    m_data = re.search(r"Impresso em:\s*(\d{2}/\d{2}/\d{4}\s*\d{2}:\d{2}:\d{2})", texto_completo)
    rodape_info = m_data.group(0) if m_data else f"Impresso em: {datetime.now().strftime('%d/%m/%Y %H:%M')}"
    data_doc = rodape_info.split()[2] if len(rodape_info.split()) >= 3 else datetime.now().strftime("%d/%m/%Y")

    m_crm = re.search(r"(CRM\d+\s+CATE\d+)", texto_completo)
    crm_info = m_crm.group(1) if m_crm else "CATE1092"

    linhas_agrupadas = []
    palavras_ordenadas = sorted(palavras, key=lambda w: (round(w[1], 1), w[0]))

    for w in palavras_ordenadas:
        x0, y0, x1, y1, _ = w[:5]
        if y0 < 85 or y0 > 775:
            continue

        adicionado = False
        for linha in linhas_agrupadas:
            if abs(linha["y_centro"] - ((y0 + y1) / 2)) < 3.5:
                linha["palavras"].append(w)
                linha["y0"] = min(linha["y0"], y0)
                linha["y1"] = max(linha["y1"], y1)
                adicionado = True
                break
        if not adicionado:
            linhas_agrupadas.append({
                "y0": y0,
                "y1": y1,
                "y_centro": (y0 + y1) / 2,
                "palavras": [w],
            })

    pacientes = []
    em_cc = []

    for linha in linhas_agrupadas:
        ws = sorted(linha["palavras"], key=lambda w: w[0])
        nome = " ".join(w[4] for w in ws if w[0] < 192)
        atendimento_raw = " ".join(w[4] for w in ws if 192 <= w[0] < 430)
        m_num_atend = re.search(r"\b(\d{6,})\b", atendimento_raw)
        atendimento = m_num_atend.group(1) if m_num_atend else atendimento_raw.strip()
        bloco_dir = " ".join(w[4] for w in ws if w[0] >= 430)

        if not nome or not bloco_dir:
            continue

        m_adm = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", bloco_dir)
        admissao = m_adm.group(1) if m_adm else ""
        leito = re.sub(r"\b\d{2}/\d{2}/\d{4}\b", "", bloco_dir).strip()
        leito = formatar_leito_exibicao(leito)

        if not leito:
            continue

        if leito.upper().startswith("CC"):
            em_cc.append({"nome": nome, "atendimento": atendimento, "admissao": admissao, "leito": leito})
            continue

        loc_key = chave_localizacao(leito)
        eh_novo = (admissao.strip() == data_doc)
        peso = PESO_ADMISSAO_NOVA if eh_novo else PESO_PACIENTE_PADRAO

        pacientes.append({
            "origem": "PDF",
            "etiquetas": ["admissão hoje"] if eh_novo else [],
            "nome": nome,
            "atendimento": atendimento,
            "admissao": admissao,
            "leito": leito,
            "loc_key": loc_key,
            "peso": peso,
            "novo": eh_novo,
            "medico_fixo": None,
            "excluido": False,
        })

    return pacientes, em_cc, data_doc, rodape_info, crm_info


def formatar_data_cabecalho(data_doc: str, num_medicos: int, total_pacs: int) -> str:
    dias_semana = [
        "Segunda-feira",
        "Terça-feira",
        "Quarta-feira",
        "Quinta-feira",
        "Sexta-feira",
        "Sábado",
        "Domingo",
    ]
    try:
        dt = datetime.strptime(data_doc, "%d/%m/%Y")
        dia_str = dias_semana[dt.weekday()]
        return f"{dia_str}, {data_doc} · {num_medicos} números · {total_pacs} pacientes"
    except Exception:
        return f"{data_doc} · {num_medicos} números · {total_pacs} pacientes"


def processar_divisao(
    pdf_bytes,
    num_medicos,
    peculiaridades,
    itens_drive,
    dups_drive,
    interconsultas_manuais,
    admissoes_manuais,
):
    doc_orig = fitz.open(stream=pdf_bytes, filetype="pdf")
    pacientes_pdf, em_cc, data_doc, rodape_info, crm_info = extrair_dados_pdf(doc_orig)
    dt_doc = parse_data_dt(data_doc) or datetime.now()

    todos_pdf_e_cc = pacientes_pdf + em_cc
    itens_drive_filtrados = []
    pulados_frequencia = []
    duplicatas_removidas = list(dups_drive)

    for it in itens_drive:
        # 1. Evita duplicidade entre planilha e PDF (inclusive pacientes em CC ou com observações entre parênteses)
        if ja_existe_na_lista(it, todos_pdf_e_cc):
            duplicatas_removidas.append(f"{it['nome']} ({it['leito']}) — já consta no PDF")
            continue

        # 2. Ignora internação futura ainda não efetivada
        dt_ped = parse_data_dt(it.get("admissao", ""))
        if dt_ped and dt_ped.date() > dt_doc.date():
            pulados_frequencia.append(f"{it['nome']} ({it['leito']}) — data futura ({it['admissao']})")
            continue

        # 3. Avalia regra do campo 'Frequencia de visitas'
        visitar_hoje, motivo_pulo = deve_visitar_hoje_por_frequencia(it.get("frequencia", ""), dt_doc)
        if not visitar_hoje:
            pulados_frequencia.append(f"{it['nome']} ({it['leito']}) — {motivo_pulo}")
            continue

        item_copia = dict(it)
        item_copia["etiquetas"] = list(it.get("etiquetas", []))

        if item_copia.get("origem") == "CONV" and item_copia.get("admissao") == data_doc:
            item_copia["novo"] = True
            item_copia["peso"] = PESO_ADMISSAO_NOVA
            if "admissão hoje" not in item_copia["etiquetas"]:
                item_copia["etiquetas"].append("admissão hoje")

        itens_drive_filtrados.append(item_copia)

    base_ja_carregada = todos_pdf_e_cc + itens_drive_filtrados

    itens_ic_extra = []
    for ic in interconsultas_manuais:
        if ja_existe_na_lista(ic, base_ja_carregada + itens_ic_extra):
            duplicatas_removidas.append(f"{ic['nome']} (IC manual) — já consta na lista")
            continue
        itens_ic_extra.append({
            "origem": "IC",
            "etiquetas": ["interconsulta"],
            "nome": ic["nome"],
            "atendimento": ic["atendimento"],
            "admissao": "",
            "leito": ic["leito"],
            "loc_key": ic["loc_key"],
            "peso": PESO_INTERCONSULTA,
            "novo": False,
            "medico_fixo": None,
            "excluido": False,
        })

    itens_adm_extra = []
    for adm in admissoes_manuais:
        if ja_existe_na_lista(adm, base_ja_carregada + itens_ic_extra + itens_adm_extra):
            duplicatas_removidas.append(f"{adm['nome']} (Admissão manual) — já consta na lista")
            continue
        itens_adm_extra.append({
            "origem": "ADM",
            "etiquetas": ["admissão hoje"],
            "nome": adm["nome"],
            "atendimento": adm["atendimento"],
            "admissao": data_doc,
            "leito": adm["leito"],
            "loc_key": adm["loc_key"],
            "peso": PESO_ADMISSAO_NOVA,
            "novo": True,
            "medico_fixo": None,
            "excluido": False,
        })

    todos_itens = pacientes_pdf + itens_drive_filtrados + itens_ic_extra + itens_adm_extra
    avisos_fixos, grupos_juntos = aplicar_peculiaridades_globais(todos_itens, peculiaridades, num_medicos)

    if duplicatas_removidas:
        avisos_fixos.insert(0, f"Duplicatas removidas ({len(duplicatas_removidas)}): {', '.join(duplicatas_removidas)}")
    if pulados_frequencia:
        avisos_fixos.insert(0, f"Pulados hoje pela frequência de visitas ({len(pulados_frequencia)}): {', '.join(pulados_frequencia)}")

    ativos = [it for it in todos_itens if not it.get("excluido")]
    media_pacs_dia = len(ativos) / max(1, num_medicos)

    fixos_por_medico = [[] for _ in range(num_medicos)]
    base_continua_livre = []
    admissoes_livres = []

    for it in ativos:
        if it["medico_fixo"] is not None:
            idx = it["medico_fixo"] - 1
            it["medico"] = it["medico_fixo"]
            fixos_por_medico[idx].append(it)
        elif it.get("novo"):
            admissoes_livres.append(it)
        else:
            base_continua_livre.append(it)

    base_continua_livre.sort(key=lambda x: (x["loc_key"], normalizar_texto(x["nome"])))

    peso_adms = sum(a["peso"] for a in admissoes_livres)
    qtd_adms = len(admissoes_livres)

    grupos_livres = particionar_blocos_continuos_dp(
        base_continua_livre,
        fixos_por_medico,
        num_medicos,
        peso_extra_global=peso_adms,
        qtd_extra_global=qtd_adms,
    )

    grupos_finais = [[] for _ in range(num_medicos)]
    for idx_med in range(num_medicos):
        for p in fixos_por_medico[idx_med]:
            grupos_finais[idx_med].append(p)
        for p in grupos_livres[idx_med]:
            p["medico"] = idx_med + 1
            grupos_finais[idx_med].append(p)

    admissoes_livres.sort(key=lambda x: x["loc_key"])
    for adm in admissoes_livres:
        idx_med = escolher_medico_admissao(adm, grupos_finais, media_pacs_dia=media_pacs_dia)
        adm["medico"] = idx_med + 1
        grupos_finais[idx_med].append(adm)

    resolver_grupos_juntos(grupos_juntos, grupos_finais, media_pacs_dia=media_pacs_dia)
    rebalancear_fronteiras_finais(grupos_finais, media_pacs_dia=media_pacs_dia)

    for idx_m in range(num_medicos):
        grupos_finais[idx_m].sort(key=lambda x: (x["loc_key"], normalizar_texto(x["nome"])))
        for p in grupos_finais[idx_m]:
            p["medico"] = idx_m + 1

    # --- Renderização visual unificada (v2.0) ---
    largura = 595.0
    altura_base = 842.0
    altura_linha = 13.4
    y_inicio_tabela = 84.0

    total_linhas_render = len(em_cc) + sum(len(g) for g in grupos_finais)
    altura_tabela = total_linhas_render * altura_linha
    altura_necessaria = max(altura_base, y_inicio_tabela + altura_tabela + 54)

    doc = fitz.open()
    page = doc.new_page(width=largura, height=altura_necessaria)

    page.draw_rect(fitz.Rect(16, 14, largura - 16, altura_necessaria - 14), color=(0.55, 0.55, 0.55), width=0.7)

    titulo_str = "BP - Cardiologia · Divisão automática"
    w_tit = fitz.get_text_length(titulo_str, fontname="hebo", fontsize=14.5)
    page.insert_text(((largura - w_tit) / 2, 38), titulo_str, fontsize=14.5, fontname="hebo", color=(0.08, 0.08, 0.08))

    sub_str = formatar_data_cabecalho(data_doc, num_medicos, sum(len(g) for g in grupos_finais))
    w_sub = fitz.get_text_length(sub_str, fontname="helv", fontsize=8.8)
    page.insert_text(((largura - w_sub) / 2, 52), sub_str, fontsize=8.8, fontname="helv", color=(0.35, 0.35, 0.35))

    x_esq = 24.0
    x_dir = largura - 24.0
    x_col_med = 516.0
    y_cab = 69.0

    page.draw_rect(fitz.Rect(x_esq, y_cab, x_dir, y_cab + 14), color=(0.65, 0.65, 0.65), fill=(0.94, 0.94, 0.94), width=0.5)
    page.insert_text((30, y_cab + 10.2), "Paciente", fontsize=8.0, fontname="hebo", color=(0.15, 0.15, 0.15))
    page.insert_text((312, y_cab + 10.2), "Atendimento", fontsize=8.0, fontname="hebo", color=(0.15, 0.15, 0.15))
    page.insert_text((368, y_cab + 10.2), "Admissão", fontsize=8.0, fontname="hebo", color=(0.15, 0.15, 0.15))
    page.insert_text((442, y_cab + 10.2), "UI / Leito", fontsize=8.0, fontname="hebo", color=(0.15, 0.15, 0.15))
    page.insert_text((537, y_cab + 10.2), "Nº", fontsize=8.0, fontname="hebo", color=(0.15, 0.15, 0.15))

    def desenhar_etiqueta_pill(x_pos, y_top, texto_pill):
        if not texto_pill:
            return 0.0
        if texto_pill == "admissão hoje":
            fill_p = (0.93, 0.97, 0.92)
            border_p = (0.45, 0.68, 0.45)
            txt_p = (0.20, 0.45, 0.22)
        elif texto_pill == "convênio":
            fill_p = (0.92, 0.94, 0.99)
            border_p = (0.50, 0.60, 0.82)
            txt_p = (0.22, 0.32, 0.58)
        else:
            fill_p = (0.99, 0.96, 0.90)
            border_p = (0.78, 0.64, 0.42)
            txt_p = (0.52, 0.36, 0.16)

        w_txt = fitz.get_text_length(texto_pill, fontname="helv", fontsize=6.0)
        largura_pill = w_txt + 6.5
        pill_rect = fitz.Rect(x_pos, y_top + 2.3, x_pos + largura_pill, y_top + altura_linha - 2.3)
        page.draw_rect(pill_rect, color=border_p, fill=fill_p, width=0.45)
        page.insert_text((x_pos + 3.2, y_top + 9.2), texto_pill, fontsize=6.0, fontname="helv", color=txt_p)
        return largura_pill

    y = y_inicio_tabela

    for item_cc in em_cc:
        row_rect = fitz.Rect(x_esq, y, x_dir, y + altura_linha)
        page.draw_rect(row_rect, color=(0.82, 0.82, 0.82), fill=(0.93, 0.93, 0.93), width=0.3)
        y_txt = y + 9.8
        page.insert_text((30, y_txt), item_cc["nome"][:42], fontsize=8.0, fontname="helv", color=(0.45, 0.45, 0.45))
        page.insert_text((312, y_txt), item_cc["atendimento"][:12], fontsize=7.8, fontname="helv", color=(0.45, 0.45, 0.45))
        page.insert_text((368, y_txt), item_cc["admissao"], fontsize=7.8, fontname="helv", color=(0.45, 0.45, 0.45))
        page.insert_text((442, y_txt), item_cc["leito"], fontsize=8.0, fontname="hebo", color=(0.45, 0.45, 0.45))
        page.insert_text((536, y_txt), "CC", fontsize=8.0, fontname="hebo", color=(0.45, 0.45, 0.45))
        y += altura_linha

    for idx_m in range(num_medicos):
        grupo = grupos_finais[idx_m]
        if not grupo:
            continue

        y_bloco_ini = y
        cor_fundo = CORES_MEDICOS[idx_m % len(CORES_MEDICOS)]

        for p in grupo:
            row_rect = fitz.Rect(x_esq, y, x_col_med, y + altura_linha)
            page.draw_rect(row_rect, color=(0.80, 0.80, 0.80), fill=cor_fundo, width=0.25)

            y_txt = y + 9.8
            etiquetas = p.get("etiquetas", [])
            max_chars = 31 if len(etiquetas) > 1 else 36
            nome_exib = p["nome"][:max_chars]
            if p.get("medico_fixo") is not None:
                nome_exib += " *"

            page.insert_text((30, y_txt), nome_exib, fontsize=8.0, fontname="helv", color=(0.08, 0.08, 0.08))

            if etiquetas:
                w_nome = fitz.get_text_length(nome_exib, fontname="helv", fontsize=8.0)
                x_pill = min(30 + w_nome + 5.5, 225.0)
                for et in etiquetas:
                    if x_pill > 275.0:
                        break
                    larg_p = desenhar_etiqueta_pill(x_pill, y, et)
                    x_pill += larg_p + 3.5

            page.insert_text((312, y_txt), (p.get("atendimento") or "")[:12], fontsize=7.8, fontname="helv", color=(0.20, 0.20, 0.20))
            page.insert_text((368, y_txt), p.get("admissao") or "", fontsize=7.8, fontname="helv", color=(0.20, 0.20, 0.20))
            page.insert_text((442, y_txt), p.get("leito") or "", fontsize=8.0, fontname="hebo", color=(0.08, 0.08, 0.08))

            y += altura_linha

        y_bloco_fim = y
        h_bloco = y_bloco_fim - y_bloco_ini
        side_rect = fitz.Rect(x_col_med, y_bloco_ini, x_dir, y_bloco_fim)
        page.draw_rect(side_rect, color=(0.65, 0.65, 0.65), fill=cor_fundo, width=0.5)
        page.draw_line((x_esq, y_bloco_fim), (x_dir, y_bloco_fim), color=(0.60, 0.60, 0.60), width=0.6)

        num_str = str(idx_m + 1)
        pac_str = f"{len(grupo)} pac."
        y_centro = y_bloco_ini + (h_bloco / 2)

        w_num = fitz.get_text_length(num_str, fontname="hebo", fontsize=17.0)
        w_pac = fitz.get_text_length(pac_str, fontname="helv", fontsize=7.2)

        page.insert_text(
            (x_col_med + (x_dir - x_col_med - w_num) / 2, y_centro + 2.0),
            num_str,
            fontsize=17.0,
            fontname="hebo",
            color=(0.14, 0.25, 0.45),
        )
        page.insert_text(
            (x_col_med + (x_dir - x_col_med - w_pac) / 2, y_centro + 12.5),
            pac_str,
            fontsize=7.2,
            fontname="helv",
            color=(0.35, 0.40, 0.48),
        )

    y_rodape = altura_necessaria - 30
    nota_rodape = (
        "Blocos seguidos de leito, tamanhos iguais. Cada um escolhe o seu número. "
        "Fonte: Tasy (relatório 1092, SUS), interconsultas e equipe própria (convênio) ativas,"
    )
    nota_rodape_2 = "admissões do NIR e convênio de hoje. O número com Mirante não recebe admissões."
    page.insert_text((24, y_rodape), nota_rodape, fontsize=6.6, fontname="helv", color=(0.45, 0.45, 0.45))
    page.insert_text((24, y_rodape + 8.5), nota_rodape_2, fontsize=6.6, fontname="helv", color=(0.45, 0.45, 0.45))

    pdf_out = doc.tobytes()
    png_out = page.get_pixmap(dpi=250).tobytes("png")

    contagem_total = [len(g) for g in grupos_finais]
    resumo_txt = "Total por número: " + " | ".join(
        f"Nº {i+1}: {contagem_total[i]}" for i in range(num_medicos)
    )

    tabela_cargas = []
    for i in range(num_medicos):
        c_total = calcular_carga_total_medico(grupos_finais[i], media_pacs_dia=media_pacs_dia)
        c_desloc = calcular_custo_deslocamento_grupo([p["loc_key"] for p in grupos_finais[i]], media_pacs_dia=media_pacs_dia)
        qtd_adm = contar_admissoes_grupo(grupos_finais[i])
        qtd_ic = sum(1 for p in grupos_finais[i] if "interconsulta" in p.get("etiquetas", []))
        qtd_conv = sum(1 for p in grupos_finais[i] if "convênio" in p.get("etiquetas", []))
        tabela_cargas.append({
            "Número": f"Nº {i+1}",
            "Pacientes": contagem_total[i],
            "Admissões": qtd_adm,
            "ICs": qtd_ic,
            "Convênio": qtd_conv,
            "Deslocamento": f"+{c_desloc:.2f}",
            "Carga Total": round(c_total, 2),
        })

    return pdf_out, png_out, resumo_txt, tabela_cargas, avisos_fixos


# --- Interface Web (Streamlit) ---
st.title("🏥 Divisão de Internados - BP Cardiologia (v2.0)")
st.caption("Bloco unificado por equipe com leitura automática de Interconsultas e Convênio do Google Drive.")

arquivo_pdf = st.file_uploader("1. Envie o PDF da lista SUS (Tasy - relatório 1092)", type=["pdf"])
num_medicos = st.number_input("2. Número de equipes/médicos hoje", min_value=2, max_value=12, value=5, step=1)

col_drv1, col_drv2 = st.columns([3, 1])
with col_drv1:
    usar_drive = st.checkbox("Sincronizar automaticamente 'Interconsultas Cardiologia BP' (Ativo = Sim)", value=True)
with col_drv2:
    if st.button("🔄 Atualizar Drive", use_container_width=True):
        st.cache_data.clear()

itens_drive = []
dups_drive = []
if usar_drive:
    itens_drive, dups_drive, erro_drive = carregar_planilha_drive_csv()
    if erro_drive:
        st.warning(f"Não foi possível ler a planilha automaticamente: {erro_drive}")
    else:
        qtd_ic_drv = sum(1 for x in itens_drive if "interconsulta" in x.get("etiquetas", []))
        qtd_conv_drv = sum(1 for x in itens_drive if "convênio" in x.get("etiquetas", []))
        with st.expander(
            f"📋 Planilha Drive sincronizada: {len(itens_drive)} ativos únicos ({qtd_ic_drv} interconsultas, {qtd_conv_drv} convênio)",
            expanded=False,
        ):
            for idx, it in enumerate(itens_drive, start=1):
                et_lbl = " + ".join(it.get("etiquetas", []))
                freq_lbl = f" · *Freq: {it['frequencia']}*" if it.get("frequencia") else ""
                st.markdown(f"**{idx}.** `{it['leito']}` — {it['nome']} *({et_lbl})*{freq_lbl}")

peculiaridades_txt = st.text_area(
    "3. Peculiaridades / Fixos / Exclusões (mantém a ação nas linhas abaixo até novo comando)",
    placeholder="Ex:\nExclua\n1700-01\tFulano de Tal\n\nM1\nMirante\n\nManter Ciclano e Beltrano com o mesmo médico",
    height=105,
)

with st.expander("4. Entradas manuais extras que ainda não estão no PDF nem na planilha (opcional)"):
    interconsultas_txt = st.text_area(
        "Interconsultas extras",
        placeholder="Ex: 3902-01 Maria da Silva",
        height=70,
    )
    admissoes_txt = st.text_area(
        "Admissões extras do NIR de hoje",
        placeholder="Ex: 1320-01 João Souza",
        height=70,
    )

linhas_ic_raw = [l.strip() for l in interconsultas_txt.splitlines() if l.strip()]
interconsultas_parsed = interpretar_texto_livre_pacientes(linhas_ic_raw, prefixo_strip_regex=r"^\[IC\]\s*", etiqueta_padrao="interconsulta")

linhas_adm_raw = [l.strip() for l in admissoes_txt.splitlines() if l.strip()]
admissoes_parsed = interpretar_texto_livre_pacientes(linhas_adm_raw, prefixo_strip_regex=r"^\[ADM\]\s*", etiqueta_padrao="admissão hoje")

if st.button("Gerar Divisão", type="primary", use_container_width=True):
    if not arquivo_pdf:
        st.error("Por favor, envie o arquivo PDF da lista primeiro.")
    else:
        peculiaridades = [l.strip() for l in peculiaridades_txt.splitlines() if l.strip()]

        pdf_out, png_out, resumo_txt, tabela_cargas, avisos_fixos = processar_divisao(
            arquivo_pdf.read(),
            int(num_medicos),
            peculiaridades,
            itens_drive,
            dups_drive,
            interconsultas_parsed,
            admissoes_parsed,
        )

        if avisos_fixos:
            for av in avisos_fixos:
                st.info(av)

        st.success(resumo_txt)
        st.image(png_out, caption="Lista Dividida - Pronta para compartilhar", use_container_width=True)

        col1, col2 = st.columns(2)
        with col1:
            st.download_button(
                "📥 Baixar Imagem (PNG)",
                data=png_out,
                file_name="lista_dividida_v2.png",
                mime="image/png",
                use_container_width=True,
            )
        with col2:
            st.download_button(
                "📄 Baixar PDF",
                data=pdf_out,
                file_name="lista_dividida_v2.pdf",
                mime="application/pdf",
                use_container_width=True,
            )

        with st.expander("📊 Detalhamento de carga, etiquetas e deslocamento por número"):
            st.table(tabela_cargas)
