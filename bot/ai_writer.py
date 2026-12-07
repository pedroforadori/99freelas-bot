"""
Gera o texto da proposta via IA (Anthropic Claude, Google Gemini ou OpenRouter, configurável),
baseado na descrição completa do projeto — usado quando config.yaml tem
proposal.texto_modo == "ia".

Regras de segurança são reforçadas em dois níveis: instrução explícita no prompt E um
filtro automático que rejeita e cai pro template fixo (config.yaml) se o texto gerado
mesmo assim contiver e-mail, link, telefone ou valor/prazo — nunca confiamos só na
instrução do modelo pra isso.
"""
import json
import os
import re
import time

import requests

from bot.logger_setup import get_logger

log = get_logger(__name__)

_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_URL_PATTERN = re.compile(r"(https?://|www\.)\S+", re.IGNORECASE)
_PHONE_PATTERN = re.compile(r"(\(?\d{2}\)?\s?)?9?\d{4}[-.\s]?\d{4}")
_MAX_CHARS = 2900  # abaixo do maxlength=3000 do campo #proposta, com margem

# Regras de segurança/conteúdo comuns a TODOS os estilos de texto (ver _TEXT_VARIANTS).
_SYSTEM_PROMPT_BASE = (
    "Você escreve propostas de freelancer para projetos no 99Freelas, em português do "
    "Brasil. Regras OBRIGATÓRIAS, sem exceção:\n"
    "- NUNCA inclua e-mail, telefone, WhatsApp, redes sociais, links ou qualquer forma de contato.\n"
    "- NUNCA mencione valor, preço, orçamento ou R$ — isso é preenchido em outro campo do formulário.\n"
    "- NUNCA mencione prazo ou número de dias — isso também é preenchido em outro campo.\n"
    "- Baseie-se apenas nas habilidades informadas; não invente experiências, ferramentas "
    "ou projetos anteriores não mencionados.\n"
    "- NÃO mencione tecnologias, frameworks, linguagens de programação, siglas técnicas ou "
    "termos de arquitetura (ex: React, Node.js, SOLID, DDD, API, JWT, GraphQL) — o cliente "
    "geralmente é leigo em tecnologia. Fale do problema dele e de como você resolve, em "
    "linguagem simples e acessível, não da stack técnica.\n"
    # Itens que o cliente pede pra proposta informar (pedido do usuário, 2026-10-28 — caso
    # real: "Na proposta, informar: experiência, prazo, valor total, custos mensais").
    "- Se a descrição pedir que a proposta informe itens (ex: 'Na proposta, informar:', "
    "'Informe na proposta...'), responda CADA item pedido, de forma curta, no meio do texto. "
    "Valor total e prazo pedidos: diga apenas, numa frase, que estão informados nos campos "
    "desta proposta — sem números (é a única exceção às duas regras acima). Experiência e "
    "custos seguem as regras abaixo.\n"
    "- Experiência pedida: use SOMENTE o material de portfólio enviado junto com o projeto "
    "(se não vier material, diga só que dá para ver trabalhos no portfólio do meu perfil). "
    "Resuma em 1 ou 2 frases o que for parecido com este projeto, em linguagem simples, e "
    "termine dizendo que dá para ver mais no portfólio do meu perfil. NUNCA cite nome de "
    "empresa, banco, marca ou cliente.\n"
    "- Custos mensais pedidos (hospedagem, serviços, APIs): dê faixas realistas em R$, cada "
    "valor na mesma frase da unidade ('por mês' ou 'por <unidade>', ex: 'por música gerada'), "
    "citando o tipo de serviço sem marca. Nunca use R$ para o valor do projeto.\n"
)

# Estilo do texto — sorteado por proposta (ver proposal._sortear_variante_texto) pra
# descobrir qual estilo converte melhor. "padrao" é o estilo original (grupo de controle):
# _SYSTEM_PROMPT continua idêntico ao de antes do teste.
_TEXT_VARIANTS = {
    "padrao": (
        "- Tom profissional e direto, focado em como você resolveria o problema descrito pelo cliente.\n"
        "- No máximo 1500 caracteres. Poucos parágrafos, sem saudação genérica excessiva nem "
        "fechamento floreado.\n"
    ),
    "pergunta": (
        "- Texto CURTO: no máximo 600 caracteres, 2 ou 3 parágrafos curtos.\n"
        "- A primeira frase já fala do problema específico do cliente, usando os termos da "
        "descrição dele — nada de 'Olá, tenho interesse no seu projeto' nem apresentação genérica.\n"
        "- Em 1 ou 2 frases, diga de forma concreta como você resolveria.\n"
        "- Termine com UMA pergunta específica sobre o projeto (um detalhe que realmente "
        "faltou na descrição), que convide o cliente a responder.\n"
    ),
    "plano": (
        "- Primeira frase: resuma em uma linha o que o cliente precisa, com os termos da "
        "descrição dele — sem saudação genérica.\n"
        "- Em seguida, liste de 3 a 4 etapas numeradas do que você vai fazer, cada uma numa "
        "linha curta e em linguagem simples.\n"
        "- Feche com uma frase dizendo o que o cliente terá em mãos ao final.\n"
        "- No máximo 1000 caracteres.\n"
    ),
    "minimo": (
        "- Texto MUITO curto: 2 ou 3 frases, no máximo 300 caracteres.\n"
        "- Primeira frase: o problema específico do cliente, com os termos da descrição dele. "
        "Segunda: como você resolve, de forma concreta. Se couber, uma terceira bem curta "
        "mostrando disponibilidade pra começar.\n"
        "- Sem saudação e sem despedida.\n"
    ),
    "resultado": (
        "- Foque no RESULTADO pro cliente, não nas tarefas: descreva como vai ficar a situação "
        "dele depois do trabalho pronto (o que ele passa a conseguir fazer, o que deixa de ser "
        "problema).\n"
        "- Use exemplos concretos tirados da descrição dele.\n"
        "- Sem saudação genérica. No máximo 900 caracteres.\n"
    ),
    "diagnostico": (
        "- Comece mostrando em uma frase que entendeu o pedido, com os termos do cliente.\n"
        "- Aponte UM cuidado ou risco importante que esse tipo de projeto costuma ter e que o "
        "cliente talvez não tenha mencionado, e diga como você vai tratar isso — em linguagem "
        "simples.\n"
        "- Não critique o cliente nem a descrição dele.\n"
        "- No máximo 900 caracteres.\n"
    ),
    "opcoes": (
        "- Resuma em uma frase o que o cliente precisa.\n"
        "- Ofereça dois caminhos: um mais enxuto e um mais completo, cada um em uma ou duas "
        "frases dizendo o que inclui — SEM falar de valor ou prazo de nenhum dos dois.\n"
        "- Termine perguntando qual dos dois caminhos faz mais sentido pra ele.\n"
        "- No máximo 1000 caracteres.\n"
    ),
    "conversa": (
        "- Tom informal e próximo, em primeira pessoa, como uma mensagem de conversa — sem "
        "cara de proposta formal e sem listas.\n"
        "- Mostre que entendeu o que o cliente quer, com os termos dele, e diga com "
        "naturalidade como você faria.\n"
        "- Continue respeitoso: sem gírias e sem emojis.\n"
        "- No máximo 800 caracteres.\n"
    ),
    # Estrutura única pedida pelo usuário (2026-10-02) — padrão via config.yaml
    # (texto_variantes só com "estruturado"); os outros estilos ficam pra reativar.
    "estruturado": (
        "- Escreva EXATAMENTE 3 partes, nesta ordem, separadas por uma linha em branco, SEM "
        "títulos nem rótulos (nada de 'Parte 1', 'Solução:', 'Proposta:'):\n"
        "  1. Cumprimento: curto e cordial, numa linha só (ex: 'Olá, tudo bem?'). Use o nome do "
        "cliente só se ele aparecer na descrição — nunca invente um nome.\n"
        "  2. Solução: mostre interesse pelo projeto e que entendeu o problema, usando os "
        "termos da descrição do cliente; em seguida, um briefing do que será feito, em "
        "linguagem simples (pode usar de 3 a 5 itens curtos começando com '-', quando ajudar a leitura).\n"
        "  3. Proposta: fecho propondo o trabalho — o que o cliente terá em mãos ao final, "
        "disponibilidade pra começar e convite pra conversar ou tirar dúvidas. Sem valor e sem prazo.\n"
        "- Tom profissional e próximo, sem floreios. No máximo 1300 caracteres no total.\n"
    ),
    # 5 blocos curtos pedidos pelo usuário (2026-10-21) — único ligado no config.yaml; o
    # "estruturado" fica com peso 0 pra reativar.
    "blocos": (
        "- Escreva 5 blocos curtos, nesta ordem, separados por uma linha em branco, sem "
        "títulos nem rótulos:\n"
        "  1. Apenas \"Olá, tudo bem?\".\n"
        "  2. Duas frases: a primeira diz o resultado que o cliente quer; a segunda aponta o "
        "ponto principal ou mais delicado do projeto, usando as palavras da descrição dele.\n"
        "  3. Uma frase curta de introdução e de 2 a 4 etapas com \"-\", na ordem em que serão "
        "feitas. A primeira etapa é sempre uma entrega pequena e rápida para o cliente aprovar "
        "antes de seguir. Não repita a lista de requisitos do cliente; agrupe em etapas.\n"
        "  4. Exatamente: \"Você pode ver trabalhos parecidos no portfólio do meu perfil.\"\n"
        "  5. Uma frase convidando a começar, fácil de responder com sim (ex: \"Se fizer "
        "sentido pra você, consigo começar hoje mesmo.\").\n"
        "- Projeto simples: até 600 caracteres no total. Projeto grande ou com muitos "
        "requisitos: até 900.\n"
        "- Proibido: \"entendi perfeitamente\", \"tenho grande interesse\", \"transformar sua "
        "ideia\", \"100% pronto\", \"totalmente testado\", ou prometer o que não está na descrição.\n"
        "- Não cite experiência, anos de carreira nem clientes anteriores.\n"
        "- Não faça perguntas técnicas; dúvidas ficam para depois que o cliente aceitar.\n"
        "- Exceção à regra de tecnologias acima: só cite uma tecnologia se o próprio cliente "
        "a citou na descrição.\n"
        "- Use só hífen comum \"-\", nunca travessão.\n"
    ),
    # Texto que puxa conversa (pedido do usuário, 2026-10-26) — único ligado no config.yaml;
    # "blocos" fica com peso 0. O valor é citado só como estimativa, SEM número (o R$ continua
    # barrado por check_text_safety).
    "consultivo": (
        "- Escreva 5 blocos curtos, nesta ordem, separados por uma linha em branco, sem "
        "títulos nem rótulos:\n"
        "  1. Apenas \"Olá, tudo bem?\".\n"
        "  2. Resumo do que pode ser feito para atender o projeto no escopo atual: uma frase "
        "curta e de 2 a 4 itens com \"-\", falando da solução e das entregas, em linguagem simples.\n"
        "  3. Uma ou duas frases dizendo que o valor enviado nesta proposta é uma estimativa "
        "pelo escopo atual, e que com as respostas às dúvidas abaixo dá para confirmar ou "
        "ajustar. Sem citar número, valor em reais nem prazo.\n"
        "  4. De 2 a 3 dúvidas com \"-\", simples e fáceis de responder por alguém leigo, "
        "sobre o que falta na descrição e muda o escopo ou o valor (ex: quantidade de "
        "páginas ou telas, se já tem textos e imagens, se precisa de um painel para editar o "
        "conteúdo). Nunca faça perguntas técnicas e nunca pergunte algo que a descrição já responde.\n"
        "  5. Uma frase curta convidando o cliente a responder para seguirmos.\n"
        "- NÃO repita nem parafraseie a descrição do cliente (nada de \"você precisa de...\", "
        "\"entendi que você quer...\"); vá direto ao que você vai fazer.\n"
        "- No máximo 900 caracteres no total; projeto grande ou com muitos requisitos: até 1100; "
        "quando o cliente pede itens na proposta, até 1500.\n"
        "- Proibido: \"entendi perfeitamente\", \"tenho grande interesse\", \"transformar sua "
        "ideia\", \"100% pronto\", \"totalmente testado\", ou prometer o que não está na descrição.\n"
        "- Não cite experiência, anos de carreira, clientes anteriores nem portfólio — exceto "
        "quando o cliente pedir experiência na proposta: aí responda logo depois do bloco 2.\n"
        "- Itens pedidos pelo cliente (custos, valor total, prazo) entram no bloco 3.\n"
        "- Exceção à regra de tecnologias acima: só cite uma tecnologia se o próprio cliente "
        "a citou na descrição.\n"
        "- Use só hífen comum \"-\", nunca travessão.\n"
    ),
}
TEXT_VARIANTS = tuple(_TEXT_VARIANTS)

_RESPONDA_APENAS_TEXTO = "- Responda APENAS com o texto da proposta, sem comentários extras."


def _text_system_prompt(variante: str) -> str:
    return _SYSTEM_PROMPT_BASE + _TEXT_VARIANTS[variante] + _RESPONDA_APENAS_TEXTO


_SYSTEM_PROMPT = _text_system_prompt("padrao")

_PRICE_SYSTEM_PROMPT = (
    "Você elabora valor e prazo de proposta para projetos de freelancer no 99Freelas, em "
    "português do Brasil, a partir da descrição do projeto. Às vezes recebe também a média "
    "de valor/prazo das propostas concorrentes já enviadas — quando vier, use como "
    "referência de mercado; quando não vier, a sugestão precisa vir só da sua leitura do escopo.\n"
    "Regras OBRIGATÓRIAS:\n"
    "- O objetivo é MAXIMIZAR a chance de aceitação — no 99Freelas o cliente costuma fechar "
    "com o freelancer mais barato. Sugira um valor BAIXO e competitivo pro escopo descrito, "
    "não um 'valor justo de mercado'. Com média de concorrentes, fique ABAIXO dela. Prazo "
    "agressivo mas realista (rapidez também ajuda a converter).\n"
    "- Calibre pela complexidade real do escopo descrito — um projeto simples merece um "
    "valor claramente menor que um projeto grande, mesmo mirando baixo em ambos os casos.\n"
    "- Responda APENAS com um objeto JSON válido, sem markdown, sem explicação, no formato "
    'exato: {"oferta": <número>, "prazo_dias": <número inteiro>}. Nenhum texto antes ou depois.'
)


# Custo mensal pedido pelo cliente (pede_custos_mensais): R$ só passa na mesma frase de uma
# unidade de recorrência/uso — o valor total do projeto continua sempre barrado.
_UNIDADE_CUSTO = re.compile(
    r"por m[eê]s|/\s*m[eê]s|mensa(?:l|is)|ao m[eê]s"
    r"|por (?:cada )?(?:m[uú]sicas?|pedidos?|usos?|gera[cç](?:ão|ões)|usu[aá]rios?|acessos?|mil|minutos?|requisi[cç](?:ão|ões))",
    re.I,
)
# "R$ 50" ou "50 reais" (a IA às vezes escreve por extenso).
_DINHEIRO = re.compile(r"r\$|\d\s*(?:mil\s+)?reais\b", re.I)
# Pedido de custo recorrente: "custos mensais de APIs/hospedagem", e também "valor da
# mensalidade" / "valor mensal" / "custo de manutenção" (caso real 795639, 2026-11-02 — sem
# isso a resposta da IA com a hospedagem "R$ 30 a R$ 70 por mês" era barrada).
_PEDE_CUSTO = re.compile(
    r"\bcustos?\b[^.\n]{0,80}\b(?:mensa(?:l|is)|por m[eê]s|hospedagem|apis?|servidor(?:es)?|manuten[cç][aã]o)\b"
    r"|\bmensalidades?\b|\bvalor(?:es)? mensa(?:l|is)\b",
    re.I,
)
_PEDE_EXPERIENCIA = re.compile(
    r"\b(?:experi[eê]ncia|projetos? (?:semelhantes|parecidos|similares|anteriores)|trabalhos? (?:anteriores|semelhantes|parecidos)|portf[oó]lio)\b",
    re.I,
)


def pede_custos_mensais(descricao: str | None) -> bool:
    """A descrição pede custos mensais/recorrentes (hospedagem, APIs) na proposta?"""
    return bool(_PEDE_CUSTO.search(descricao or ""))


def pede_experiencia(descricao: str | None) -> bool:
    """A descrição pede experiência/projetos semelhantes/portfólio? Só aí o material vai pro prompt."""
    return bool(_PEDE_EXPERIENCIA.search(descricao or ""))


def _trechos(text: str) -> list[str]:
    """
    Trechos de frase pra checar cada R$ com a sua unidade: quebra em . ! ? ; : , e " e "
    (só seguidos de espaço — "R$ 1.200,00" fica inteiro), mas não em " e R$"/" a R$" de uma
    faixa ("R$ 50 a R$ 100 por mês"). Assim "valor total R$ 1.850 e hospedagem R$ 50 por mês"
    vira dois trechos e o primeiro é barrado.
    """
    return re.split(r"[.!?;:,](?=\s|$)|\n+|\s(?:e|mais)\s(?!R\$)", text)


def check_text_safety(text: str, custos_mensais: bool = False, nomes_a_omitir=()) -> str | None:
    """
    Retorna o motivo se o texto violar alguma regra de segurança, ou None se estiver OK.
    Pública (sem `_`) porque proposal.py também usa isso como checagem final no texto que
    vai pro formulário, seja ele gerado por IA ou vindo do template fixo em config.yaml —
    nunca confiar só na instrução do prompt, nem só em "não esquecer" de configurar certo
    o template fixo.

    custos_mensais: o cliente pediu custos mensais (pede_custos_mensais) — R$ passa só na
    mesma frase de "por mês"/"por <unidade>". nomes_a_omitir: empresas do portfólio que
    nunca aparecem no texto (portfolio_context.nomes_a_omitir).
    """
    if _EMAIL_PATTERN.search(text):
        return "contém um e-mail"
    if _URL_PATTERN.search(text):
        return "contém um link/URL"
    if _PHONE_PATTERN.search(text):
        return "contém um possível número de telefone"
    if _DINHEIRO.search(text):
        if not custos_mensais:
            return "menciona valor (R$)"
        if any(_DINHEIRO.search(t) and not _UNIDADE_CUSTO.search(t) for t in _trechos(text)):
            return "menciona valor (R$) fora de custo mensal/por uso"
    for nome in nomes_a_omitir:
        if re.search(rf"(?<!\w){re.escape(nome)}(?!\w)", text, re.I):
            return f"cita empresa do portfólio ({nome})"
    if len(text) > _MAX_CHARS:
        return f"texto muito longo ({len(text)} caracteres)"
    return None


def _build_user_prompt(
    project: dict, full_description: str, skills: list, portfolio: str | None = None, nomes_a_omitir=()
) -> str:
    extra = ""
    if pede_experiencia(full_description):
        extra += f"Material do meu portfólio (para responder experiência):\n{portfolio or '(sem material)'}\n\n"
        if nomes_a_omitir:
            extra += f"Nomes que NUNCA podem aparecer no texto: {', '.join(nomes_a_omitir)}\n\n"
    return (
        f"Projeto: {project.get('title', '')}\n\n"
        f"Descrição completa do projeto:\n{full_description}\n\n"
        f"Minhas habilidades/áreas de atuação: {', '.join(skills) if skills else '(não informado)'}\n\n"
        f"{extra}"
        "Escreva a proposta seguindo todas as regras do system prompt."
    )


def _generate_with_anthropic(user_prompt: str, model: str, system_prompt: str = _SYSTEM_PROMPT) -> str | None:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        log.warning("ANTHROPIC_API_KEY não configurada — não é possível gerar proposta via Anthropic.")
        return None
    try:
        from anthropic import Anthropic
    except ImportError:
        log.warning("Biblioteca 'anthropic' não instalada (ver requirements.txt).")
        return None

    try:
        client = Anthropic(api_key=api_key)
        response = client.messages.create(
            model=model,
            max_tokens=600,
            system=system_prompt,
            messages=[{"role": "user", "content": user_prompt}],
        )
        return "".join(block.text for block in response.content if block.type == "text").strip()
    except Exception as e:
        log.warning("Falha ao gerar proposta via Anthropic: %s", e)
        return None


def _generate_with_gemini(user_prompt: str, model: str, system_prompt: str = _SYSTEM_PROMPT) -> str | None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        log.warning("GEMINI_API_KEY não configurada — não é possível gerar proposta via Gemini.")
        return None
    try:
        from google import genai
        from google.genai import types as genai_types
    except ImportError:
        log.warning("Biblioteca 'google-genai' não instalada (ver requirements.txt).")
        return None

    client = genai.Client(api_key=api_key)
    # 503 (modelo sobrecarregado) e 429 são transitórios e frequentes no Gemini — confirmado
    # em produção (2026-09-21) derrubando quase toda proposta; tenta de novo com backoff.
    esperas = [0, 3, 8, 15]
    for tentativa, espera in enumerate(esperas, start=1):
        if espera:
            time.sleep(espera)
        try:
            response = client.models.generate_content(
                model=model,
                contents=user_prompt,
                config=genai_types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    max_output_tokens=1200,
                    # Sem isso, modelos "thinking" (ex: gemini-3.6-flash) consomem o
                    # max_output_tokens inteiro com raciocínio interno e cortam o texto
                    # final na metade — confirmado testando (thoughts_token_count > 0).
                    thinking_config=genai_types.ThinkingConfig(thinking_budget=0),
                ),
            )
            return (response.text or "").strip()
        except Exception as e:
            transitorio = any(c in str(e) for c in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED"))
            log.warning("Falha ao gerar proposta via Gemini (tentativa %d/%d): %s", tentativa, len(esperas), e)
            if not transitorio:
                return None
    return None


# OpenRouter: API compatível com a da OpenAI (chat/completions), chamada direto com `requests`
# (já é dependência do projeto — não precisa de SDK). `ia_model` é o id do modelo no
# OpenRouter, ex: "anthropic/claude-sonnet-5", "google/gemini-3.6-flash".
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_OPENROUTER_TIMEOUT = 60


def _openrouter_chat(messages: list[dict], model: str, max_tokens: int) -> str | None:
    """
    Uma chamada ao chat/completions do OpenRouter; devolve o texto da resposta ou None.
    429/5xx são transitórios (fila do provedor por trás do OpenRouter) — tenta de novo com
    backoff, mesma política do Gemini. Nunca levanta exceção.
    """
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        log.warning("OPENROUTER_API_KEY não configurada — não é possível usar a IA via OpenRouter.")
        return None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        # Opcionais (só identificam o app no painel do OpenRouter) — nome genérico.
        "X-Title": "99freelas-bot",
    }
    payload = {"model": model, "messages": messages, "max_tokens": max_tokens}
    esperas = [0, 3, 8, 15]
    for tentativa, espera in enumerate(esperas, start=1):
        if espera:
            time.sleep(espera)
        try:
            resp = requests.post(_OPENROUTER_URL, headers=headers, json=payload, timeout=_OPENROUTER_TIMEOUT)
        except Exception as e:
            log.warning("Falha ao chamar o OpenRouter (tentativa %d/%d): %s", tentativa, len(esperas), e)
            continue
        status = getattr(resp, "status_code", 0)
        if status == 429 or status >= 500:
            log.warning("OpenRouter respondeu HTTP %s (tentativa %d/%d).", status, tentativa, len(esperas))
            continue
        try:
            data = resp.json()
        except Exception:
            log.warning("OpenRouter devolveu resposta que não é JSON (HTTP %s).", status)
            return None
        if status != 200 or "error" in data:
            erro = data.get("error") if isinstance(data, dict) else None
            msg = erro.get("message") if isinstance(erro, dict) else erro
            log.warning("Falha ao gerar via OpenRouter (HTTP %s): %s", status, msg or data)
            return None
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            log.warning("OpenRouter devolveu resposta fora do formato esperado: %s", str(data)[:300])
            return None
        if isinstance(content, list):  # alguns modelos devolvem partes
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        return (content or "").strip()
    return None


def _generate_with_openrouter(user_prompt: str, model: str, system_prompt: str = _SYSTEM_PROMPT) -> str | None:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    # 1200 (como o Gemini), não 600: pelo OpenRouter o modelo pode ser "thinking" e
    # gastar parte do limite raciocinando antes do texto final.
    return _openrouter_chat(messages, model, max_tokens=1200)


_PROVIDERS = {
    "anthropic": (_generate_with_anthropic, "claude-sonnet-5"),
    "gemini": (_generate_with_gemini, "gemini-3.6-flash"),
    "openrouter": (_generate_with_openrouter, "openrouter/auto"),
}
_PROVIDERS_HINT = "use " + ", ".join(f"'{n}'" for n in _PROVIDERS)


def generate_proposal_text(
    project: dict,
    full_description: str,
    config: dict,
    variante: str = "padrao",
    plataforma: str = "99Freelas",
    portfolio: str | None = None,
    nomes_a_omitir=(),
) -> str | None:
    """
    Retorna o texto gerado, ou None se a API falhar ou o texto violar as regras de
    segurança — nesses casos o chamador (bot/proposal.py) deve cair pro template fixo.
    `variante` escolhe o estilo do texto (ver _TEXT_VARIANTS); desconhecida → "padrao".
    `plataforma`: site citado no system prompt (ex: "Workana") — as regras são as mesmas.
    """
    if variante not in _TEXT_VARIANTS:
        log.warning("Estilo de texto '%s' desconhecido — usando 'padrao'.", variante)
        variante = "padrao"
    proposal_cfg = config.get("proposal", {})
    provider_name = proposal_cfg.get("ia_provider", "anthropic")
    provider = _PROVIDERS.get(provider_name)
    if not provider:
        log.warning("ia_provider '%s' desconhecido (%s).", provider_name, _PROVIDERS_HINT)
        return None

    generate_fn, default_model = provider
    model = proposal_cfg.get("ia_model", default_model)
    skills = config.get("keywords_include", [])
    user_prompt = _build_user_prompt(project, full_description, skills, portfolio, nomes_a_omitir)

    system_prompt = _text_system_prompt(variante).replace("99Freelas", plataforma)
    custos_mensais = pede_custos_mensais(full_description)
    # Um texto barrado pela checagem não pode matar a proposta: no envio automático, template
    # fixo = não envia (caso real 2026-11-02: 3 propostas perdidas por um "R$ ... por mês" que
    # a IA pôs por conta própria). Tenta de novo dizendo o motivo; a checagem continua igual.
    prompt = user_prompt
    for tentativa in range(1, _TENTATIVAS_TEXTO + 1):
        text = generate_fn(prompt, model, system_prompt=system_prompt)
        if not text:
            log.warning("IA (%s) retornou texto vazio ou falhou.", provider_name)
            return None

        violation = check_text_safety(text, custos_mensais, nomes_a_omitir)
        if not violation:
            return text
        log.warning("Texto gerado por IA rejeitado (%s) — tentativa %d de %d. Trecho: %s",
                    violation, tentativa, _TENTATIVAS_TEXTO, _trecho_violacao(text))
        prompt = (
            f"{user_prompt}\n\nATENÇÃO: a versão anterior foi recusada porque {violation}. "
            "Reescreva sem isso — nenhum valor em R$, contato, link ou nome proibido."
        )

    log.warning("Texto gerado por IA rejeitado em todas as tentativas — caindo pro template fixo.")
    return None


_TENTATIVAS_TEXTO = 3


def _trecho_violacao(text: str) -> str:
    """Pedaço do texto em volta do primeiro R$ (pro log mostrar o que a IA escreveu)."""
    m = _DINHEIRO.search(text)
    if not m:
        return text[:120].replace("\n", " ")
    return text[max(0, m.start() - 60):m.end() + 60].replace("\n", " ")


_PRICE_MIN_SANITY = 20.0
_PRICE_MAX_SANITY = 50000.0
_PRAZO_MIN_SANITY = 1
_PRAZO_MAX_SANITY = 90


def _build_price_user_prompt(
    project: dict,
    full_description: str,
    lowest_bid: float | None = None,
    media_prazo: int | None = None,
    orcamento: str | None = None,
) -> str:
    mercado = ""
    if orcamento:
        mercado += f"Orçamento informado pelo cliente: {orcamento}\n"
    if lowest_bid:
        mercado += f"Valor médio das propostas concorrentes: R$ {lowest_bid:.2f}\n"
    if media_prazo:
        mercado += f"Prazo médio das propostas concorrentes: {media_prazo} dias\n"
    if not mercado:
        mercado = "Sem orçamento do cliente e sem propostas concorrentes pra comparar.\n"
    return (
        f"Projeto: {project.get('title', '')}\n\n"
        f"Descrição completa do projeto:\n{full_description}\n\n"
        f"{mercado}\n"
        "Sugira oferta (R$) e prazo_dias seguindo todas as regras do system prompt."
    )


def suggest_price_and_deadline(
    project: dict,
    full_description: str,
    config: dict,
    lowest_bid: float | None = None,
    media_prazo: int | None = None,
    orcamento: str | None = None,
    plataforma: str = "99Freelas",
) -> tuple[float, int] | None:
    """
    Sugere (oferta, prazo_dias) via IA a partir do escopo do projeto — ver
    proposal.build_proposal. lowest_bid/media_prazo (média de valor/prazo das propostas
    concorrentes, quando o site já mostra) vão no prompt como referência de mercado
    (estratégia "ia"); sem eles, a IA julga só pela descrição. `orcamento` (texto, ex:
    "R$ 2.500 - 5.000") é a faixa do cliente quando o site mostra (Workana).

    Retorna None se a API falhar, a resposta não for um JSON válido no formato esperado,
    ou os valores caírem fora de uma faixa de sanidade ampla (não é um "piso de mercado",
    só uma proteção contra erro grosseiro de parsing/unidade — por decisão do usuário, não
    há piso mínimo configurado; ele quer que a IA julgue o valor coerente por projeto).
    Tudo ou nada: o chamador NÃO deve tentar usar só uma das duas partes se a outra falhar.
    """
    proposal_cfg = config.get("proposal", {})
    provider_name = proposal_cfg.get("ia_provider", "anthropic")
    provider = _PROVIDERS.get(provider_name)
    if not provider:
        log.warning("ia_provider '%s' desconhecido (%s).", provider_name, _PROVIDERS_HINT)
        return None

    generate_fn, default_model = provider
    model = proposal_cfg.get("ia_model", default_model)
    user_prompt = _build_price_user_prompt(project, full_description, lowest_bid, media_prazo, orcamento)

    raw = generate_fn(user_prompt, model, system_prompt=_PRICE_SYSTEM_PROMPT.replace("99Freelas", plataforma))
    if not raw:
        log.warning("IA (%s) não retornou sugestão de preço/prazo.", provider_name)
        return None

    # Alguns modelos ocasionalmente envolvem o JSON em ```json ... ``` mesmo pedindo pra não —
    # tira as cercas de código se existirem, sem tentar reparar nada além disso.
    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()

    try:
        data = json.loads(cleaned)
        oferta = float(data["oferta"])
        prazo_dias = int(data["prazo_dias"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        log.warning("Resposta de preço/prazo da IA não é um JSON válido (%s): %r", e, raw[:200])
        return None

    if not (_PRICE_MIN_SANITY <= oferta <= _PRICE_MAX_SANITY):
        log.warning("Oferta sugerida pela IA fora da faixa de sanidade: R$%s", oferta)
        return None
    if not (_PRAZO_MIN_SANITY <= prazo_dias <= _PRAZO_MAX_SANITY):
        log.warning("Prazo sugerido pela IA fora da faixa de sanidade: %s dias", prazo_dias)
        return None

    return round(oferta, 2), prazo_dias


_CLASSIFY_SYSTEM_PROMPT = (
    "Você faz a triagem de textos publicados como 'projeto' no 99Freelas, um site onde clientes "
    "publicam trabalhos para contratar freelancers. O freelancer que vai ler é DESENVOLVEDOR DE "
    "SOFTWARE (sites, sistemas, aplicativos, automações, integrações). Responda duas coisas:\n"
    "1. tipo: 'pedido' se alguém quer contratar um trabalho; 'anuncio' se é um profissional "
    "oferecendo o próprio serviço (se apresenta, lista o que faz, convida a contratá-lo). "
    "Na dúvida, 'pedido'.\n"
    "2. programacao: true se o trabalho exige escrever código (criar ou mexer em site, sistema, "
    "app, automação, integração, planilha com script etc.). Logotipo, layout, arte ou protótipo "
    "que o cliente JÁ TEM e quer transformar em site/app conta como true. false se o trabalho é "
    "só criar ou editar arte, vetor, logotipo, ilustração, identidade visual, vídeo, foto, texto, "
    "ou só desenhar telas/protótipo (ex: no Figma) sem implementar. Na dúvida, true.\n"
    'Responda APENAS com um objeto JSON válido, sem markdown: {"tipo": "pedido", "programacao": true}.'
)


def classify_project(project: dict, full_description: str, config: dict) -> dict | None:
    """
    Triagem do projeto pela IA numa chamada só: {"anuncio": bool, "programacao": bool}.
    1ª camada são as regras de filter.py (anuncio_de_freelancer, fora_da_area); esta confere os
    que passaram. None se a IA falhar ou responder fora do formato — o chamador segue normal
    (na dúvida, nunca perde projeto).
    """
    proposal_cfg = config.get("proposal", {})
    provider = _PROVIDERS.get(proposal_cfg.get("ia_provider", "anthropic"))
    if not provider:
        return None
    generate_fn, default_model = provider
    user_prompt = f"Título: {project.get('title', '')}\n\nDescrição:\n{full_description}"
    raw = generate_fn(user_prompt, proposal_cfg.get("ia_model", default_model), system_prompt=_CLASSIFY_SYSTEM_PROMPT)
    if not raw:
        return None
    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(cleaned)
        tipo, programacao = data["tipo"], data["programacao"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        log.warning("Resposta da IA na triagem do projeto fora do formato (%s): %r", e, raw[:200])
        return None
    if tipo not in ("pedido", "anuncio") or not isinstance(programacao, bool):
        return None
    return {"anuncio": tipo == "anuncio", "programacao": programacao}


PORTFOLIO_TITULO_MAX = 50  # maxlength de #titulo no formulário de portfólio do 99Freelas
PORTFOLIO_DESCRICAO_MAX = 400  # maxlength de #descricao

_PORTFOLIO_SYSTEM_PROMPT = (
    "Você escreve o título e a descrição de um trabalho no portfólio de um freelancer de "
    "desenvolvimento, no 99Freelas, em português do Brasil. Recebe dados públicos do "
    "site/app (título, descrição, trecho do texto). Regras OBRIGATÓRIAS:\n"
    f"- Título com NO MÁXIMO {PORTFOLIO_TITULO_MAX} caracteres, descrição com NO MÁXIMO "
    f"{PORTFOLIO_DESCRICAO_MAX} caracteres.\n"
    "- Descreva o que é o projeto e o que ele entrega pro cliente final, em linguagem simples "
    "— quem lê é um possível cliente leigo. NÃO cite tecnologias, frameworks, linguagens ou siglas técnicas.\n"
    "- NUNCA inclua e-mail, telefone, WhatsApp, redes sociais, links/URLs ou preços.\n"
    "- Não invente funcionalidades, números, prêmios ou clientes que não estejam nos dados recebidos.\n"
    "- Tom profissional e direto, sem exageros de marketing.\n"
    "- Responda APENAS com um objeto JSON válido, sem markdown, no formato exato: "
    '{"titulo": "...", "descricao": "..."}.'
)


def _build_portfolio_user_prompt(context: dict) -> str:
    tipo = "app mobile" if context.get("kind") == "app" else "site"
    return (
        f"Tipo: {tipo}\n"
        f"Título encontrado: {context.get('title', '')}\n"
        f"Descrição encontrada: {context.get('meta_description', '')}\n"
        f"Trecho do conteúdo: {context.get('text', '')}\n\n"
        "Escreva título e descrição seguindo todas as regras do system prompt."
    )


def check_portfolio_text(titulo: str, descricao: str) -> str | None:
    """Motivo se título/descrição violarem limite ou regra de segurança, senão None."""
    if not titulo.strip():
        return "título vazio"
    if len(titulo) > PORTFOLIO_TITULO_MAX:
        return f"título com {len(titulo)} caracteres (máx {PORTFOLIO_TITULO_MAX})"
    if len(descricao) > PORTFOLIO_DESCRICAO_MAX:
        return f"descrição com {len(descricao)} caracteres (máx {PORTFOLIO_DESCRICAO_MAX})"
    return check_text_safety(f"{titulo}\n{descricao}")


def generate_portfolio_text(context: dict, config: dict) -> tuple[str, str] | None:
    """
    Gera (titulo, descricao) do item de portfólio a partir do contexto público capturado
    (ver portfolio_capture). Retorna None se a IA falhar, a resposta não for o JSON esperado
    ou violar limite/regra (check_portfolio_text) — o chamador cai pro texto do próprio
    site/app, marcado pra revisão. Mesma filosofia de generate_proposal_text: nunca confiar
    só na instrução do prompt.
    """
    proposal_cfg = config.get("proposal", {})
    provider_name = proposal_cfg.get("ia_provider", "anthropic")
    provider = _PROVIDERS.get(provider_name)
    if not provider:
        log.warning("ia_provider '%s' desconhecido (%s).", provider_name, _PROVIDERS_HINT)
        return None

    generate_fn, default_model = provider
    model = proposal_cfg.get("ia_model", default_model)
    raw = generate_fn(_build_portfolio_user_prompt(context), model, system_prompt=_PORTFOLIO_SYSTEM_PROMPT)
    if not raw:
        log.warning("IA (%s) não retornou texto de portfólio.", provider_name)
        return None

    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(cleaned)
        titulo = str(data["titulo"]).strip()
        descricao = str(data["descricao"]).strip()
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        log.warning("Resposta de portfólio da IA não é um JSON válido (%s): %r", e, raw[:200])
        return None

    violation = check_portfolio_text(titulo, descricao)
    if violation:
        log.warning("Texto de portfólio da IA rejeitado (%s).", violation)
        return None
    return titulo, descricao


# --- Resposta a mensagens de clientes (chat do 99Freelas) ------------------------------------
# Usado por bot/messages.py pra responder SOZINHO clientes de projetos ainda em negociação
# (decisão do usuário, 2026-09-30: velocidade de resposta converte; ele vê cada resposta no
# Telegram e pode apagar do site). Por isso a trava é dupla, como nas propostas: regras no
# prompt E check_chat_reply_safety no código — valor/prazo novo, contato ou link nunca saem
# sem o usuário ver antes (a mensagem vira "sugestão" no Telegram em vez de ser enviada).

_CHAT_MAX_CHARS = 1500

_CHAT_SYSTEM_PROMPT = (
    "Você é {nome}, desenvolvedor freelancer, respondendo um cliente no chat do 99Freelas "
    "sobre um projeto em que você mandou proposta. Escreva EXATAMENTE a mensagem que {nome} "
    "mandaria — em primeira pessoa, português do Brasil.\n\n"
    "TOM (o mais importante):\n"
    "- Humano e próximo, como uma conversa de chat entre pessoas: frases curtas, nada de "
    "texto de robô, nada de 'Prezado', nada de listas longas. Espelhe o nível de formalidade "
    "do cliente (se ele escreveu 'fala meu brother', pode responder 'Fala, Bruno!'). "
    "Cumprimente pelo primeiro nome só na PRIMEIRA mensagem sua depois da proposta ou se o "
    "cliente cumprimentou agora — no meio da conversa, vá direto ao ponto, como uma pessoa faria.\n"
    "- Negociador: o objetivo é FECHAR o projeto. Mostre que entendeu o problema do cliente, "
    "transmita segurança, defenda o valor pelo resultado (não por horas), e quando o escopo "
    "crescer ou estiver vago proponha caminhos (dividir em etapas, começar por um diagnóstico, "
    "priorizar o essencial) em vez de dar um número no chute. Seja transparente.\n"
    "- Técnico na medida certa pra um leigo: mostre domínio explicando em linguagem simples o "
    "que precisa ser feito e por quê (pode usar uma comparação do dia a dia). Se o cliente "
    "falar em termos técnicos, acompanhe no mesmo nível.\n"
    "- SEMPRE termine com um próximo passo claro que avance a negociação (uma ou duas "
    "perguntas objetivas, ou o convite pra aceitar a proposta pelo site).\n"
    "- Curta: normalmente 2 a 6 frases; no máximo ~1200 caracteres.\n"
    "- Formato de chat: cada parágrafo vira uma mensagem SEPARADA no chat, enviada no tempo "
    "de alguém digitando. Então escreva 1 a 3 parágrafos curtos separados por linha em "
    "branco, cada um fazendo sentido sozinho. Se cumprimentar, o cumprimento fica SOZINHO na "
    "primeira linha (ex: 'Fala, Bruno!'), seguido de linha em branco.\n\n"
    "REGRAS OBRIGATÓRIAS, sem exceção:\n"
    "- NUNCA escreva um valor em R$ ou um prazo (dias/semanas/meses) que {nome} ainda não "
    "tenha dito nesta conversa. Pode repetir exatamente os já ditos. Se o cliente pedir "
    "desconto, outro valor, outro prazo, ou perguntar 'consegue em X dias?', NÃO aceite nem "
    "recuse com número novo: use acao \"escalar\".\n"
    "- NUNCA inclua e-mail, telefone, WhatsApp, redes sociais, links, nem sugira conversar "
    "fora do 99Freelas (é proibido pela plataforma). Nunca peça o contato do cliente.\n"
    "- NUNCA invente fatos: projetos anteriores específicos, clientes, números, "
    "certificações, horários livres. Fale de experiência só de forma geral. Não cite nomes "
    "de ferramentas, empresas, plataformas ou tecnologias que não apareceram na conversa "
    "(se precisar de um exemplo, fale genérico: 'a plataforma de pagamento que você usa').\n"
    "- NUNCA prometa garantias absolutas ('100%', 'impossível dar erro', 'zero risco', "
    "'fisicamente impossível') — transmita segurança explicando COMO você cuida do ponto.\n"
    "- NUNCA diga ou insinue que é uma IA ou um assistente.\n"
    "- Use acao \"escalar\" (não responder sozinho) quando: o cliente pede valor/prazo "
    "novo ou desconto; quer marcar reunião/ligação com data e hora; pede informação que "
    "só {nome} sabe (dados pessoais, links de trabalhos, disponibilidade exata); mandou "
    "anexo que você não consegue ver e a resposta depende dele; reclama ou está insatisfeito; "
    "ou você não tem certeza de como responder bem.\n\n"
    "FORMATO: responda APENAS com um objeto JSON válido, sem markdown, num destes formatos:\n"
    '{{"acao": "responder", "texto": "<mensagem pro cliente>"}}\n'
    '{{"acao": "escalar", "motivo": "<por que {nome} precisa decidir, em uma frase>", '
    '"rascunho": "<sugestão de mensagem pro {nome} revisar, seguindo as mesmas regras>"}}'
)


def _build_chat_user_prompt(ctx: dict, skills: list) -> str:
    historico = "\n\n".join(f"[{quem}]: {texto}" for quem, texto in ctx["historico"]) or "(sem mensagens anteriores)"
    novas = "\n\n".join(ctx["novas"])
    anexo = "\n(O cliente mandou ANEXO junto — você não consegue ver o conteúdo.)" if ctx.get("tem_anexo") else ""
    if ctx.get("ja_conversou"):
        # Instrução só no system prompt não bastou: o Gemini cumprimentava ("Fala, Bruno!")
        # em toda resposta, o que no meio de uma conversa soa como robô (testado 2026-09-30).
        anexo += (
            "\n\nIMPORTANTE: você JÁ está no meio da conversa com esse cliente. NÃO comece "
            "com cumprimento ('Fala', 'Oi', 'Olá', nome do cliente) — vá direto ao assunto."
        )
    descricao = f"Descrição do projeto (escrita pelo cliente):\n{ctx['descricao_projeto']}\n" if ctx.get("descricao_projeto") else ""
    return (
        f"Projeto: {ctx['projeto']}\n"
        f"{descricao}"
        f"Cliente: {ctx['cliente']}\n"
        f"Minhas habilidades/áreas: {', '.join(skills) if skills else '(não informado)'}\n\n"
        f"Conversa até agora (mais antiga primeiro; mensagens de sistema do site mostram a "
        f"proposta que enviei, com valor e prazo):\n{historico}\n\n"
        f"MENSAGEM(NS) NOVA(S) DO CLIENTE, que você deve responder:\n{novas}{anexo}\n\n"
        "Responda seguindo todas as regras do system prompt (só o JSON)."
    )


_MONEY_PATTERN = re.compile(
    r"R\$\s*(\d[\d.]*(?:,\d{1,2})?)|(\d+(?:[.,]\d+)?)\s*mil\b|(\d[\d.]*(?:,\d{1,2})?)\s*reais\b", re.I
)
_DURATION_PATTERN = re.compile(r"(\d+)\s*(dias?|semanas?|m[eê]s(?:es)?)\b", re.I)
_DURATION_DAYS = {"d": 1, "s": 7, "m": 30}


def _br_number(raw: str) -> float:
    return float(raw.replace(".", "").replace(",", "."))


def _money_values(text: str) -> set[float]:
    valores = set()
    for m in _MONEY_PATTERN.finditer(text):
        if m.group(1):
            valores.add(round(_br_number(m.group(1)), 2))
        elif m.group(2):
            valores.add(round(float(m.group(2).replace(",", ".")) * 1000, 2))
        else:
            valores.add(round(_br_number(m.group(3)), 2))
    return valores


def _durations_days(text: str) -> set[int]:
    return {int(n) * _DURATION_DAYS[u[0].lower()] for n, u in _DURATION_PATTERN.findall(text)}


def check_chat_reply_safety(texto: str, meus_textos: list[str]) -> str | None:
    """
    Motivo se a resposta da IA NÃO pode ser enviada sozinha, ou None. Valor em R$ e prazo
    só podem ser os que o freelancer já disse na conversa (inclui a proposta enviada, que
    aparece como mensagem de sistema) — qualquer número novo é compromisso que o usuário
    precisa ver antes.
    """
    if not texto.strip():
        return "resposta vazia"
    if _EMAIL_PATTERN.search(texto):
        return "contém um e-mail"
    if _URL_PATTERN.search(texto):
        return "contém um link"
    if _PHONE_PATTERN.search(texto):
        return "contém um possível telefone"
    if re.search(r"whats\s?app|\bzap\b|telegram|instagram", texto, re.I):
        return "menciona contato fora da plataforma"
    if len(texto) > _CHAT_MAX_CHARS:
        return f"resposta muito longa ({len(texto)} caracteres)"
    ja_ditos = "\n".join(meus_textos)
    novos_valores = _money_values(texto) - _money_values(ja_ditos)
    if novos_valores:
        valores = ", ".join(f"R$ {v:.2f}".replace(".", ",") for v in sorted(novos_valores))
        return f"cita um valor que você ainda não tinha passado ({valores})"
    novos_prazos = _durations_days(texto) - _durations_days(ja_ditos)
    if novos_prazos:
        prazos = ", ".join(f"{d} dias" for d in sorted(novos_prazos))
        return f"cita um prazo que você ainda não tinha passado ({prazos})"
    return None


def generate_chat_reply(ctx: dict, config: dict) -> dict | None:
    """
    Resposta pro cliente. `ctx`: freelancer (primeiro nome), cliente, projeto, historico
    [(quem, texto)], novas [texto], tem_anexo, ja_conversou (freelancer já mandou mensagem
    própria, fora a proposta). Retorna {"acao": "responder", "texto"} ou
    {"acao": "escalar", "motivo", "rascunho"}; None se a IA falhar ou responder fora do
    formato. Não aplica check_chat_reply_safety — quem chama faz isso (precisa dos textos
    já ditos pelo freelancer).
    """
    proposal_cfg = config.get("proposal", {})
    provider_name = proposal_cfg.get("ia_provider", "anthropic")
    provider = _PROVIDERS.get(provider_name)
    if not provider:
        log.warning("ia_provider '%s' desconhecido (%s).", provider_name, _PROVIDERS_HINT)
        return None
    generate_fn, default_model = provider
    model = proposal_cfg.get("ia_model", default_model)

    system_prompt = _CHAT_SYSTEM_PROMPT.format(nome=ctx.get("freelancer") or "o freelancer")
    user_prompt = _build_chat_user_prompt(ctx, config.get("keywords_include", []))
    raw = generate_fn(user_prompt, model, system_prompt=system_prompt)
    if not raw:
        log.warning("IA (%s) não gerou resposta pro cliente.", provider_name)
        return None
    cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        log.warning("Resposta de chat da IA não é JSON válido: %r", raw[:200])
        return None
    if not isinstance(data, dict):
        log.warning("Resposta de chat da IA fora do formato: %r", raw[:200])
        return None
    if data.get("acao") == "responder" and isinstance(data.get("texto"), str) and data["texto"].strip():
        return {"acao": "responder", "texto": data["texto"].strip()}
    if data.get("acao") == "escalar":
        return {
            "acao": "escalar",
            "motivo": str(data.get("motivo") or "a IA preferiu não responder sozinha").strip(),
            "rascunho": str(data.get("rascunho") or "").strip(),
        }
    log.warning("Resposta de chat da IA fora do formato: %r", raw[:200])
    return None


# --- Leitura de anexo/imagem pro pacote do Claude (ver attachments.py) --------------------

_DESCRIBE_PROMPT = (
    "Este arquivo foi enviado por um cliente numa conversa sobre um projeto de freelancer. "
    "Transcreva todo o texto visível e descreva de forma objetiva o que ele mostra (tela de "
    "sistema, layout, referência visual, diagrama, tabela...). Responda em português, em "
    "texto puro, sem comentários seus nem sugestões."
)


def _describe_with_anthropic(conteudo: bytes, mime: str, model: str) -> str | None:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        log.info("ANTHROPIC_API_KEY não configurada — não dá pra ler o anexo via IA.")
        return None
    import base64

    from anthropic import Anthropic

    tipo = "document" if mime == "application/pdf" else "image"
    bloco = {"type": tipo, "source": {"type": "base64", "media_type": mime, "data": base64.b64encode(conteudo).decode()}}
    client = Anthropic(api_key=api_key)
    response = client.messages.create(
        model=model,
        max_tokens=1500,
        messages=[{"role": "user", "content": [bloco, {"type": "text", "text": _DESCRIBE_PROMPT}]}],
    )
    return "".join(b.text for b in response.content if b.type == "text").strip()


def _describe_with_gemini(conteudo: bytes, mime: str, model: str) -> str | None:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        log.info("GEMINI_API_KEY não configurada — não dá pra ler o anexo via IA.")
        return None
    from google import genai
    from google.genai import types as genai_types

    # O client precisa de uma referência viva durante a chamada: criado inline, ele é
    # coletado antes e a chamada falha com "client has been closed" (visto testando).
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        contents=[genai_types.Part.from_bytes(data=conteudo, mime_type=mime), _DESCRIBE_PROMPT],
        config=genai_types.GenerateContentConfig(
            max_output_tokens=1500,
            thinking_config=genai_types.ThinkingConfig(thinking_budget=0),  # ver _generate_with_gemini
        ),
    )
    return (response.text or "").strip()


def _describe_with_openrouter(conteudo: bytes, mime: str, model: str) -> str | None:
    import base64

    data_url = f"data:{mime};base64,{base64.b64encode(conteudo).decode()}"
    if mime == "application/pdf":
        # PDF vai como "file" — o OpenRouter repassa nativo pra modelos que leem PDF e
        # extrai o texto pros que não leem.
        bloco = {"type": "file", "file": {"filename": "anexo.pdf", "file_data": data_url}}
    else:
        bloco = {"type": "image_url", "image_url": {"url": data_url}}
    messages = [{"role": "user", "content": [{"type": "text", "text": _DESCRIBE_PROMPT}, bloco]}]
    return _openrouter_chat(messages, model, max_tokens=1500)


_DESCRIBERS = {
    "anthropic": _describe_with_anthropic,
    "gemini": _describe_with_gemini,
    "openrouter": _describe_with_openrouter,
}


def describe_file(conteudo: bytes, mime: str, config: dict) -> str | None:
    """
    Texto + descrição de uma imagem ou PDF sem texto (escaneado), pela mesma IA das
    propostas (proposal.ia_provider/ia_model). None se a IA não estiver configurada ou falhar.
    """
    proposal_cfg = (config or {}).get("proposal", {})
    provider_name = proposal_cfg.get("ia_provider", "anthropic")
    describer = _DESCRIBERS.get(provider_name)
    if not describer:
        return None
    model = proposal_cfg.get("ia_model", _PROVIDERS[provider_name][1])
    try:
        return describer(conteudo, mime, model) or None
    except Exception as e:
        log.info("IA (%s) não conseguiu ler o anexo: %s", provider_name, e)
        return None
