#!/usr/bin/env python3
"""Bot de currículos personalizados por vaga (grátis: Groq / Gemini / OpenRouter ':free').

Para cada vaga: lê a descrição (link ou texto colado), monta um currículo de 1 página focado no que a vaga pede,
uma carta de apresentação e o e-mail de candidatura. Um SEGUNDO modelo confere se nada foi inventado.
Usa SÓ o que está em perfil.md: reescreve, reordena e destaca, mas não cria experiência que você não tem.

Uso:
  bash curriculo.sh                      -> pergunta o link da vaga (ou você cola o texto)
  bash curriculo.sh <link ou arquivo>    -> uma vaga
  bash curriculo.sh lote vagas.txt       -> várias vagas (um link por linha)
  bash curriculo.sh testar               -> testa as chaves do .env
Saída: pasta saida/<data>_<empresa>_<cargo>/ com curriculo.pdf, curriculo.txt, carta.txt, email.txt
e uma linha nova em candidaturas.csv.
"""
import csv
import html
import json
import os
import re
import shutil
import smtplib
import subprocess
import sys
import unicodedata
from datetime import date
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path

import requests
from fpdf import FPDF
from fpdf.enums import XPos, YPos
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

PASTA = Path(__file__).resolve().parent
PERFIL = PASTA / "perfil.md"
SAIDA = PASTA / "saida"
REGISTRO = PASTA / "candidaturas.csv"


# ----------------------------------------------------------------------------------------------- configuração
def carregar_env() -> None:
    arq = PASTA / ".env"
    if not arq.exists():
        return
    for linha in arq.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if not linha or linha.startswith("#") or "=" not in linha:
            continue
        k, v = linha.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


carregar_env()

# provedor -> (url, variável da chave, variável do modelo, modelo padrão)
PROVEDORES = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "GROQ_MODEL", "openai/gpt-oss-120b"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY", "GEMINI_MODEL",
               "gemini-flash-latest"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "OPENROUTER_MODEL", None),
}
# quem escreve e quem confere: o verificador tenta usar um provedor DIFERENTE do que escreveu
ORDEM_ESCRITOR = ["groq", "gemini", "openrouter"]
ORDEM_VERIFICADOR = ["gemini", "openrouter", "groq"]


def configurados(ordem: list[str]) -> list[tuple[str, str]]:
    rotas = []
    for prov in ordem:
        url, k_env, m_env, padrao = PROVEDORES[prov]
        modelo = os.environ.get(m_env) or padrao
        if os.environ.get(k_env) and modelo:
            if prov == "openrouter" and not modelo.endswith(":free"):
                print(f"  (ignorando openrouter:{modelo}: só modelos ':free' são usados, para não gerar custo)")
                continue
            rotas.append((prov, modelo))
    return rotas


def cliente(prov: str) -> OpenAI:
    url, k_env, _, _ = PROVEDORES[prov]
    return OpenAI(base_url=url, api_key=os.environ[k_env], timeout=120, max_retries=1)


def extrair_json(texto: str) -> dict:
    texto = (texto or "").strip()
    texto = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto)
    try:
        return json.loads(texto)
    except json.JSONDecodeError:
        ini, fim = texto.find("{"), texto.rfind("}")
        if ini >= 0 and fim > ini:
            return json.loads(texto[ini:fim + 1])
        raise


def chamar_ia(ordem: list[str], sistema: str, usuario: str, evitar: str | None = None,
              max_tokens: int = 6000) -> tuple[dict, str]:
    """Tenta cada provedor configurado até um responder um JSON válido. Devolve (json, provedor)."""
    rotas = configurados(ordem)
    if evitar:  # outro modelo primeiro; o mesmo só se não tiver jeito
        rotas = [r for r in rotas if r[0] != evitar] + [r for r in rotas if r[0] == evitar]
    if not rotas:
        sys.exit("Nenhuma chave configurada no .env (precisa de GROQ_API_KEY ou GEMINI_API_KEY).")
    erros = []
    for prov, modelo in rotas:
        extra = {"reasoning_effort": "medium"} if prov == "groq" and "gpt-oss" in modelo else {}
        for usar_formato in (True, False):
            try:
                args = dict(model=modelo, max_tokens=max_tokens, temperature=0.3,
                            messages=[{"role": "system", "content": sistema}, {"role": "user", "content": usuario}])
                if usar_formato:
                    args["response_format"] = {"type": "json_object"}
                if extra:
                    args["extra_body"] = extra
                r = cliente(prov).chat.completions.create(**args)
                return extrair_json(r.choices[0].message.content), prov
            except APIStatusError as e:
                if e.status_code == 400 and usar_formato:
                    continue  # alguns modelos não aceitam o modo JSON: tenta sem
                motivo = {429: "cota esgotada por agora", 401: "chave inválida", 403: "chave sem permissão",
                          404: "modelo não existe mais", 413: "texto grande demais"}.get(e.status_code, f"erro {e.status_code}")
                erros.append(f"{prov}:{modelo}: {motivo}")
                break
            except (APIConnectionError, APITimeoutError):
                erros.append(f"{prov}:{modelo}: sem conexão / demorou demais")
                break
            except (json.JSONDecodeError, ValueError):
                erros.append(f"{prov}:{modelo}: resposta fora do formato")
                if not usar_formato:
                    break
        print(f"  ...{erros[-1]}. Tentando o próximo provedor.")
    sys.exit("Nenhum provedor respondeu:\n  " + "\n  ".join(erros))


# ----------------------------------------------------------------------------------------------- vaga
class _Texto(HTMLParser):
    PULAR = {"script", "style", "noscript", "svg", "head", "nav", "footer"}
    BLOCO = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "section", "article", "tr"}

    def __init__(self):
        super().__init__()
        self.partes, self.pular = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.PULAR:
            self.pular += 1
        elif tag in self.BLOCO:
            self.partes.append("\n- " if tag == "li" else "\n")

    def handle_endtag(self, tag):
        if tag in self.PULAR and self.pular:
            self.pular -= 1
        elif tag in self.BLOCO:
            self.partes.append("\n")

    def handle_data(self, data):
        if not self.pular:
            self.partes.append(data)


def html_para_texto(h: str) -> str:
    p = _Texto()
    p.feed(html.unescape(h or "") if "&lt;" in (h or "") else (h or ""))
    linhas = (re.sub(r"[ \t\xa0]+", " ", l).strip() for l in "".join(p.partes).splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(l for l in linhas if l not in ("", "-")))


def vaga_de_url(url: str) -> str:
    r = requests.get(url, timeout=30, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36",
        "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.6"})
    r.raise_for_status()
    pagina = r.text
    # muitos sites de vaga (Gupy, LinkedIn, Indeed, InfoJobs...) trazem a vaga em JSON-LD "JobPosting"
    for bloco in re.findall(r"(?is)<script[^>]*application/ld\+json[^>]*>(.*?)</script>", pagina):
        try:
            dados = json.loads(bloco.strip())
        except json.JSONDecodeError:
            continue
        itens = dados if isinstance(dados, list) else dados.get("@graph", [dados])
        for item in itens:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                org = item.get("hiringOrganization") or {}
                empresa = org.get("name", "") if isinstance(org, dict) else str(org)
                return f"Cargo: {item.get('title', '')}\nEmpresa: {empresa}\n\n{html_para_texto(item.get('description', ''))}"
    return html_para_texto(pagina)


def ler_colado() -> str:
    print("Cole a descrição da vaga e, numa linha sozinha, digite FIM e Enter:")
    linhas = []
    for linha in sys.stdin:
        if linha.strip().upper() == "FIM":
            break
        linhas.append(linha.rstrip("\n"))
    return "\n".join(linhas).strip()


def obter_vaga(fonte: str | None) -> tuple[str, str]:
    """Devolve (texto da vaga, de onde veio)."""
    if not fonte:
        fonte = input("Link da vaga (ou Enter para colar o texto): ").strip()
    if fonte.startswith(("http://", "https://")):
        try:
            texto = vaga_de_url(fonte)
        except requests.RequestException as e:
            print(f"Não consegui abrir o link ({type(e).__name__}).")
            texto = ""
        if len(texto) >= 400:
            return texto, fonte
        print("O site não mostrou a descrição para o bot (alguns exigem login). Copie o texto da vaga no navegador.")
        return (ler_colado() if sys.stdin.isatty() else ""), fonte
    if fonte and Path(fonte).is_file():
        return Path(fonte).read_text(encoding="utf-8"), fonte
    return ler_colado(), "texto colado"


# ----------------------------------------------------------------------------------------------- IA
SIS_ANALISE = """Você analisa vagas de emprego. Responda SÓ um JSON:
{"empresa": "", "cargo": "", "local": "", "modelo_trabalho": "presencial|híbrido|remoto|não informado",
 "idioma": "pt|en|es (idioma em que a vaga está escrita)",
 "requisitos_obrigatorios": [], "desejaveis": [], "palavras_chave": ["termos técnicos e de negócio que filtros automáticos (ATS) procurariam"],
 "email_candidatura": "e-mail para enviar o currículo, SÓ se a vaga pedir isso explicitamente; senão vazio",
 "instrucoes_candidatura": "o que a vaga pede para a candidatura (assunto do e-mail, código da vaga, etc.); senão vazio"}
Não invente: o que não estiver na vaga fica vazio."""

SIS_CURRICULO = """Você é um especialista em currículos que passam em filtros automáticos (ATS) e convencem recrutadores.
Monte o currículo do candidato para ESTA vaga, usando EXCLUSIVAMENTE fatos do PERFIL.

REGRAS DE HONESTIDADE (obrigatórias):
- Pode reescrever, resumir, reordenar, omitir o que não interessa e traduzir para o idioma da vaga.
- NUNCA invente experiência, empresa, cargo, data, número, resultado, certificação, ferramenta, nível de idioma ou tempo de experiência.
- Use as palavras-chave da vaga SÓ onde o perfil comprova aquilo (ex.: o perfil diz "fiz APIs em Flask" -> pode escrever "APIs REST em Python (Flask)").
- O que a vaga pede e o perfil não tem vai em "lacunas", nunca no currículo.
- Cada tecnologia/feito fica ligado ao projeto ou emprego onde o perfil diz que aconteceu: não transfira de um para outro.
- Campo sem informação no perfil (local, período, link...) fica vazio "": não deduza nem complete.
- Concordância de gênero conforme o perfil (ex.: "Obrigada" / "Obrigado").

NÍVEL: não exagere senioridade. Nada de "sólida experiência", "vasta experiência", "especialista" ou anos de
experiência que o perfil não comprova; descreva o que foi feito, com fatos, e deixe o recrutador concluir.
ESTILO: 1 página (no máximo 4 itens por experiência e 4 projetos, os mais relevantes para a vaga). Verbos de ação, resultados concretos quando o perfil tiver. Coloque primeiro o que mais combina com a vaga.
Sem foto, idade, estado civil ou CPF. Escreva no idioma da vaga.

Responda SÓ um JSON:
{"nome": "", "titulo": "título profissional alinhado à vaga (verdadeiro)", "contato": "cidade · telefone · e-mail · LinkedIn · GitHub (o que houver no perfil)",
 "resumo": "3 a 4 linhas",
 "competencias": ["no máximo 14, as mais relevantes para a vaga primeiro"],
 "experiencias": [{"cargo": "", "empresa": "", "periodo": "", "local": "", "itens": ["2 a 5 itens"]}],
 "projetos": [{"nome": "", "descricao": "1 a 2 linhas", "link": ""}],
 "formacao": [{"curso": "", "instituicao": "", "periodo": ""}],
 "cursos": ["certificações/cursos relevantes"], "idiomas": ["Inglês - intermediário"],
 "aderencia": {"nota": "número de 0 a 100 (100 = atende tudo que a vaga pede)", "pontos_fortes": [], "lacunas": ["requisitos da vaga que o perfil não comprova"]},
 "carta": "carta de apresentação de 120 a 180 palavras, específica para a empresa e a vaga, só com fatos do perfil, sem clichês",
 "assunto_email": "assunto do e-mail de candidatura (siga as instruções da vaga, se houver)",
 "corpo_email": "e-mail curto (4 a 6 linhas) que acompanha o currículo em anexo"}
Listas sem conteúdo ficam vazias []."""

SIS_VERIFICA = """Você é um auditor de currículos. Compare o CURRÍCULO GERADO com o PERFIL (a única fonte da verdade).
Liste toda afirmação do currículo, da carta ou do e-mail que NÃO tem apoio no perfil: ferramentas, tecnologias,
empresas, cargos, datas, números, resultados, certificações, tempo de experiência, nível de idioma, formação.
Também conta como invenção atribuir algo ao lugar errado: uma tecnologia, tarefa ou resultado que o perfil liga a
UM projeto/emprego não pode aparecer como feito em OUTRO (ex.: "implementei APIs REST no projeto X" quando o perfil
não diz que o projeto X tem API REST). Confira a carta e o e-mail frase por frase com o mesmo rigor do currículo.
Reescrever, resumir e traduzir NÃO é invenção. Generalizar algo que o perfil comprova também não.
Responda SÓ um JSON: {"invencoes": [{"trecho": "texto do currículo", "motivo": "por que não está no perfil"}]}
Se estiver tudo certo: {"invencoes": []}"""


URL_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:[\w-]+\.)+(?:com|io|br|dev|app|me|net|org)(?:/[^\s)\]>,;]*)?", re.I)


def _norm_url(u: str) -> str:
    return re.sub(r"^(?:https?://)?(?:www\.)?", "", u.strip().rstrip("/.").lower())


def remover_links_inventados(cv: dict, perfil: str) -> list[str]:
    """Checagem SEM IA: todo link do currículo/carta/e-mail precisa estar escrito no perfil. Os outros são apagados."""
    validos = {_norm_url(u) for u in URL_RE.findall(perfil)}
    removidos = []

    def limpar(texto: str) -> str:
        def troca(m):
            u = m.group(0)
            if "@" in texto[max(0, m.start() - 1):m.start()] or _norm_url(u) in validos:
                return u  # e-mail (parte depois do @) ou link verdadeiro
            removidos.append(u)
            return ""
        return re.sub(r"\(\s*\)", "", URL_RE.sub(troca, texto or "")).strip(" ·|-")

    for p in cv.get("projetos") or []:
        if isinstance(p, dict) and p.get("link") and _norm_url(p["link"]) not in validos:
            removidos.append(p["link"])
            p["link"] = ""
        if isinstance(p, dict):
            p["descricao"] = limpar(p.get("descricao", ""))
    for campo in ("contato", "resumo", "carta", "corpo_email"):
        if cv.get(campo):
            cv[campo] = limpar(cv[campo])
    return removidos


def montar(perfil: str, vaga: str) -> tuple[dict, dict, list]:
    print("1/3 Lendo a vaga...")
    analise, _ = chamar_ia(ORDEM_ESCRITOR, SIS_ANALISE, "VAGA:\n" + vaga[:14000], max_tokens=3000)
    print(f"    {analise.get('cargo') or '?'} — {analise.get('empresa') or '?'}")

    print("2/3 Montando o currículo para essa vaga...")
    pedido = (f"PERFIL DO CANDIDATO (única fonte de fatos):\n{perfil}\n\n"
              f"ANÁLISE DA VAGA:\n{json.dumps(analise, ensure_ascii=False)}\n\nVAGA COMPLETA:\n{vaga[:10000]}")
    cv, escritor = chamar_ia(ORDEM_ESCRITOR, SIS_CURRICULO, pedido)

    print("3/3 Conferindo com outro modelo se nada foi inventado...")
    problemas = []
    for rodada in range(3):
        auditoria, verificador = chamar_ia(ORDEM_VERIFICADOR, SIS_VERIFICA,
                                 f"PERFIL:\n{perfil}\n\nCURRÍCULO GERADO:\n{json.dumps(cv, ensure_ascii=False)}",
                                 evitar=escritor, max_tokens=3000)
        problemas = [p for p in auditoria.get("invencoes", []) if isinstance(p, dict) and p.get("trecho")]
        if not problemas:
            if verificador == escritor:
                print("    Atenção: a conferência foi feita pelo MESMO modelo que escreveu (a cota do outro acabou).")
                problemas = [{"trecho": "conferência fraca", "motivo": "o modelo que escreveu também conferiu, porque a "
                              "cota do outro acabou por hoje: leia o currículo e a carta com atenção antes de enviar"}]
            else:
                print("    Ok: tudo bate com o seu perfil.")
            break
        if rodada == 2:
            break
        print(f"    Encontrei {len(problemas)} trecho(s) sem base no perfil. Corrigindo...")
        # 2ª correção: outro modelo, para não repetir o mesmo erro
        cv, escritor = chamar_ia(ORDEM_ESCRITOR, SIS_CURRICULO, pedido + "\n\nVERSÃO ANTERIOR:\n"
                                 + json.dumps(cv, ensure_ascii=False) + "\n\nREESCREVA as frases que contêm estes trechos "
                                 "(no currículo, na carta e no e-mail) para que fiquem 100% fiéis ao perfil, e devolva o "
                                 "JSON completo:\n" + json.dumps(problemas, ensure_ascii=False),
                                 evitar=escritor if rodada == 1 else None)
    inventados = remover_links_inventados(cv, perfil)
    if inventados:
        print(f"    Removi {len(inventados)} link(s) que não estão no seu perfil: {', '.join(inventados)}")
    return analise, cv, problemas


# ----------------------------------------------------------------------------------------------- arquivos
def achar_fonte() -> tuple[str, str] | None:
    pares = [("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
             ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
              "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
             ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf")]
    return next(((r, b) for r, b in pares if Path(r).exists() and Path(b).exists()), None)


def lista(v) -> list:
    return [x for x in (v or []) if x]


def gerar_pdf(cv: dict, destino: Path) -> None:
    """Tenta caber em 1 página: se passar, encolhe fonte e espaços aos poucos (até 80%)."""
    for k in (1.0, 0.95, 0.9, 0.85, 0.8):
        pdf = _desenhar_pdf(cv, k)
        if pdf.pages_count == 1:
            break
    pdf.output(str(destino))
    if pdf.pages_count > 1:
        print(f"    Aviso: o currículo ficou com {pdf.pages_count} páginas. Rode de novo ou enxugue o perfil.md.")


def _desenhar_pdf(cv: dict, k: float) -> FPDF:
    pdf = FPDF(format="A4")
    pdf.set_margins(16 * k, 13 * k, 16 * k)
    pdf.set_auto_page_break(True, 12 * k)
    pular = lambda mm: pdf.ln(mm * k)
    fonte = achar_fonte()
    if fonte:
        pdf.add_font("F", "", fonte[0])
        pdf.add_font("F", "B", fonte[1])
        nome_fonte, limpar = "F", (lambda s: str(s))
    else:  # sem fonte TTF: Helvetica só aceita latin-1
        nome_fonte = "Helvetica"
        limpar = lambda s: str(s).replace("•", "-").replace("—", "-").replace("–", "-").encode("latin-1", "replace").decode("latin-1")
    pdf.add_page()
    cinza, preto, azul = (90, 90, 90), (20, 20, 20), (25, 70, 140)

    def texto(t, tam=9.5, estilo="", cor=preto, alt=4.6, recuo=0):
        pdf.set_font(nome_fonte, estilo, tam * k)
        pdf.set_text_color(*cor)
        pdf.set_x(pdf.l_margin + recuo)
        pdf.multi_cell(0, alt * k, limpar(t), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    def secao(titulo):
        pular(2.2)
        texto(titulo.upper(), 10.5, "B", azul, 5.5)
        pdf.set_draw_color(*azul)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
        pular(1.4)

    def item(t):
        pdf.set_font(nome_fonte, "", 9.5 * k)
        pdf.set_text_color(*preto)
        pdf.set_x(pdf.l_margin + 1)
        pdf.cell(4, 4.6 * k, limpar("•") if fonte else "-")
        pdf.multi_cell(0, 4.6 * k, limpar(t), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    en = cv.get("_idioma") == "en"
    texto(cv.get("nome", ""), 19, "B", preto, 8)
    if cv.get("titulo"):
        texto(cv["titulo"], 11, "", azul, 5.5)
    if cv.get("contato"):
        texto(cv["contato"], 9, "", cinza, 4.6)
    if cv.get("resumo"):
        secao("Summary" if en else "Resumo")
        texto(cv["resumo"])
    if lista(cv.get("competencias")):
        secao("Skills" if en else "Competências")
        texto("  •  ".join(lista(cv["competencias"])) if fonte else "  -  ".join(lista(cv["competencias"])))
    if lista(cv.get("experiencias")):
        secao("Experience" if en else "Experiência")
        for e in lista(cv["experiencias"]):
            texto(" — ".join(x for x in (e.get("cargo"), e.get("empresa")) if x), 10, "B", preto, 5)
            info = " · ".join(x for x in (e.get("periodo"), e.get("local")) if x)
            if info:
                texto(info, 8.8, "", cinza, 4.4)
            for i in lista(e.get("itens")):
                item(i)
            pular(1.2)
    if lista(cv.get("projetos")):
        secao("Projects" if en else "Projetos")
        for p in lista(cv["projetos"]):
            texto(p.get("nome", "") + (f"  ({p['link']})" if p.get("link") else ""), 9.8, "B", preto, 4.8)
            if p.get("descricao"):
                texto(p["descricao"])
            pular(0.8)
    if lista(cv.get("formacao")):
        secao("Education" if en else "Formação")
        for f in lista(cv["formacao"]):
            texto(" — ".join(x for x in (f.get("curso"), f.get("instituicao")) if x), 9.8, "B", preto, 4.8)
            if f.get("periodo"):
                texto(f["periodo"], 8.8, "", cinza, 4.4)
    if lista(cv.get("cursos")):
        secao("Courses & certifications" if en else "Cursos e certificações")
        for c in lista(cv["cursos"]):
            item(c)
    if lista(cv.get("idiomas")):
        secao("Languages" if en else "Idiomas")
        texto("  ·  ".join(lista(cv["idiomas"])))
    return pdf


def gerar_txt(cv: dict) -> str:
    partes = [cv.get("nome", ""), cv.get("titulo", ""), cv.get("contato", ""), "", cv.get("resumo", ""), ""]
    if lista(cv.get("competencias")):
        partes += ["COMPETÊNCIAS", ", ".join(lista(cv["competencias"])), ""]
    if lista(cv.get("experiencias")):
        partes.append("EXPERIÊNCIA")
        for e in lista(cv["experiencias"]):
            partes.append(" — ".join(x for x in (e.get("cargo"), e.get("empresa"), e.get("periodo")) if x))
            partes += [f"- {i}" for i in lista(e.get("itens"))] + [""]
    if lista(cv.get("projetos")):
        partes.append("PROJETOS")
        partes += [f"- {p.get('nome', '')}: {p.get('descricao', '')} {p.get('link', '')}".rstrip() for p in lista(cv["projetos"])]
        partes.append("")
    if lista(cv.get("formacao")):
        partes.append("FORMAÇÃO")
        partes += [" — ".join(x for x in (f.get("curso"), f.get("instituicao"), f.get("periodo")) if x) for f in lista(cv["formacao"])]
        partes.append("")
    for titulo, chave in (("CURSOS", "cursos"), ("IDIOMAS", "idiomas")):
        if lista(cv.get(chave)):
            partes += [titulo] + [f"- {x}" for x in lista(cv[chave])] + [""]
    return "\n".join(partes).strip() + "\n"


def slug(t: str) -> str:
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-zA-Z0-9]+", "-", t).strip("-").lower()[:40] or "vaga"


def nome_arquivo_pdf(cv: dict) -> str:
    nome = "-".join(p.capitalize() for p in slug(cv.get("nome") or "candidato").split("-"))
    return f"Curriculo-{nome}.pdf"


def registrar(linha: dict) -> None:
    novo = not REGISTRO.exists()
    with REGISTRO.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(linha))
        if novo:
            w.writeheader()
        w.writerow(linha)


# ----------------------------------------------------------------------------------------------- WhatsApp
def avisar(msg: str, anexo: Path | None = None) -> None:
    """Manda mensagem no WhatsApp pelo Hermes (`hermes send`: sem IA, sem custo). Ligado com NOTIFICAR_WHATSAPP=1.
    Se o Hermes não estiver instalado ou falhar, só avisa na tela: o bot continua funcionando sem ele."""
    if os.environ.get("NOTIFICAR_WHATSAPP") != "1":
        return
    hermes = shutil.which("hermes") or str(Path.home() / ".local/bin/hermes")
    if not Path(hermes).exists():
        print("  (aviso no WhatsApp desligado: Hermes não encontrado)")
        return
    if anexo:
        anexo = Path(anexo).resolve()  # o Hermes só anexa com caminho completo e sem espaços
        msg += f"\nMEDIA:{anexo}" if " " not in str(anexo) else f"\n(PDF em: {anexo})"
    try:
        r = subprocess.run([hermes, "send", "-q", "-t", os.environ.get("WHATSAPP_DESTINO", "whatsapp")],
                           input=msg, text=True, capture_output=True, timeout=90)
        if r.returncode != 0:
            print(f"  (não consegui avisar no WhatsApp: {(r.stderr or r.stdout).strip()[:200]})")
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"  (não consegui avisar no WhatsApp: {e})")


# ----------------------------------------------------------------------------------------------- e-mail
def enviar_email(para: str, assunto: str, corpo: str, anexo: Path) -> None:
    remetente, senha = os.environ["EMAIL_REMETENTE"], os.environ["EMAIL_SENHA_APP"]
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = remetente, para, assunto
    msg.set_content(corpo)
    msg.add_attachment(anexo.read_bytes(), maintype="application", subtype="pdf", filename=anexo.name)
    with smtplib.SMTP_SSL(os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORTA", "465"))) as s:
        s.login(remetente, senha.replace(" ", ""))
        s.send_message(msg)


# ----------------------------------------------------------------------------------------------- fluxo
def ler_perfil() -> str:
    if not PERFIL.exists():
        sys.exit("Falta o arquivo perfil.md (seus dados).")
    perfil = PERFIL.read_text(encoding="utf-8")
    if "PREENCHA" in perfil:
        avisar("O bot de currículos ainda não tem seus dados: preencha o perfil.md no PC.")
        sys.exit("Preencha o perfil.md com os seus dados (e apague as marcações PREENCHA) antes de gerar currículos.")
    return perfil


def processar(fonte: str | None, perfil: str, perguntar_envio: bool = True) -> bool:
    vaga, origem = obter_vaga(fonte)
    if len(vaga) < 150:
        print("Texto da vaga muito curto: pulei essa.")
        avisar(f"Não consegui ler a vaga {origem} (o site pede login ou bloqueia robôs).\n"
               "Copie o texto da vaga e me mande assim:\nvaga: <cole o texto aqui>")
        return False
    analise, cv, problemas = montar(perfil, vaga)
    cv["_idioma"] = analise.get("idioma", "pt")

    pasta = SAIDA / f"{date.today().isoformat()}_{slug(analise.get('empresa'))}_{slug(analise.get('cargo'))}"
    pasta.mkdir(parents=True, exist_ok=True)
    pdf = pasta / nome_arquivo_pdf(cv)
    gerar_pdf(cv, pdf)
    (pasta / "curriculo.txt").write_text(gerar_txt(cv), encoding="utf-8")
    (pasta / "carta.txt").write_text(cv.get("carta", "").strip() + "\n", encoding="utf-8")
    email_vaga = (analise.get("email_candidatura") or "").strip()
    (pasta / "email.txt").write_text(f"Para: {email_vaga or '(a vaga não informou e-mail)'}\n"
                                     f"Assunto: {cv.get('assunto_email', '')}\n\n{cv.get('corpo_email', '')}\n", encoding="utf-8")
    (pasta / "vaga.txt").write_text(f"Fonte: {origem}\n\n{vaga}\n", encoding="utf-8")
    (pasta / "dados.json").write_text(json.dumps({"analise": analise, "curriculo": cv, "alertas": problemas},
                                                 ensure_ascii=False, indent=2), encoding="utf-8")

    ad = cv.get("aderencia") or {}
    print(f"\nPronto: {pasta}")
    print(f"  Aderência à vaga: {ad.get('nota', '?')}/100")
    for p in lista(ad.get("pontos_fortes"))[:4]:
        print(f"  + {p}")
    for l in lista(ad.get("lacunas"))[:5]:
        print(f"  - falta: {l}")
    if problemas:
        print("  ATENÇÃO, confira estes trechos antes de enviar (o verificador achou que não estão no seu perfil):")
        for p in problemas:
            print(f"    ! {p.get('trecho')}  ({p.get('motivo', '')})")

    enviado = "não"
    if email_vaga and perguntar_envio and sys.stdin.isatty():
        if not (os.environ.get("EMAIL_REMETENTE") and os.environ.get("EMAIL_SENHA_APP")):
            print(f"  A vaga pede envio para {email_vaga}. Para o bot enviar sozinho, configure EMAIL_* no .env.")
        else:
            print(f"\n  Para: {email_vaga}\n  Assunto: {cv.get('assunto_email', '')}\n  Anexo: {pdf.name}\n")
            if input("  Enviar agora? (s/n): ").strip().lower() == "s":
                try:
                    enviar_email(email_vaga, cv.get("assunto_email", ""), cv.get("corpo_email", ""), pdf)
                    enviado = "sim"
                    print("  Enviado.")
                except (smtplib.SMTPException, OSError) as e:
                    print(f"  Não consegui enviar: {e}")
    elif not email_vaga:
        print("  Essa vaga é por site/formulário: anexe o PDF (ou cole o curriculo.txt) e a carta.txt lá.")

    resumo = [f"Currículo pronto: {analise.get('cargo') or '?'} — {analise.get('empresa') or '?'}",
              f"Aderência: {ad.get('nota', '?')}/100"]
    if lista(ad.get("lacunas")):
        resumo.append("Falta: " + ", ".join(lista(ad["lacunas"])[:4]))
    if problemas:
        resumo.append("ATENÇÃO: confira o PDF, o verificador desconfiou de: " + "; ".join(p["trecho"] for p in problemas)[:300])
    if email_vaga and enviado != "sim":
        resumo.append(f"A vaga pede envio por e-mail para {email_vaga}. Assunto: {cv.get('assunto_email', '')}")
    elif not email_vaga:
        resumo.append(f"Candidatura pelo site: {origem}" if origem.startswith("http") else "Candidatura pelo site da vaga.")
    resumo.append("Carta de apresentação:\n" + cv.get("carta", "").strip())
    avisar("\n".join(resumo), pdf)

    registrar({"data": date.today().isoformat(), "empresa": analise.get("empresa", ""), "cargo": analise.get("cargo", ""),
               "aderencia": ad.get("nota", ""), "fonte": origem, "email": email_vaga, "enviado": enviado,
               "status": "enviado" if enviado == "sim" else "pronto", "pasta": pasta.name})
    return True


def testar() -> None:
    for prov, modelo in configurados(ORDEM_ESCRITOR):
        try:
            cliente(prov).chat.completions.create(model=modelo, max_tokens=16,
                                                  messages=[{"role": "user", "content": "Responda apenas: ok"}])
            print(f"  ok      {prov}:{modelo}")
        except APIStatusError as e:
            print(f"  FALHOU  {prov}:{modelo}: erro {e.status_code}" + (" (cota esgotada por agora)" if e.status_code == 429 else ""))
        except (APIConnectionError, APITimeoutError):
            print(f"  FALHOU  {prov}:{modelo}: sem conexão")
    if os.environ.get("EMAIL_REMETENTE") and os.environ.get("EMAIL_SENHA_APP"):
        try:
            with smtplib.SMTP_SSL(os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORTA", "465"))) as s:
                s.login(os.environ["EMAIL_REMETENTE"], os.environ["EMAIL_SENHA_APP"].replace(" ", ""))
            print("  ok      e-mail (login no SMTP)")
        except (smtplib.SMTPException, OSError) as e:
            print(f"  FALHOU  e-mail: {e}")
    else:
        print("  -       e-mail não configurado (opcional)")


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "testar":
        return testar()
    perfil = ler_perfil()
    if args and args[0] == "lote":
        if len(args) < 2 or not Path(args[1]).is_file():
            sys.exit("Uso: bash curriculo.sh lote vagas.txt   (um link por linha)")
        links = [l.strip() for l in Path(args[1]).read_text(encoding="utf-8").splitlines()
                 if l.strip() and not l.strip().startswith("#")]
        for n, link in enumerate(links, 1):
            print(f"\n===== Vaga {n}/{len(links)}: {link}")
            processar(link, perfil)
        return
    if not processar(args[0] if args else None, perfil):
        sys.exit(3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelado.")
