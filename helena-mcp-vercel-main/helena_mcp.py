"""
Server MCP para a API da Helena (HelenaCRM) — modo multi-tenant.

Cobertura: Contatos, Equipes, Etiquetas, Horário de Atendimento, Usuários,
Envios, Conversas, Chatbots, Mensagens Agendadas, Sequências, Cards e Painéis.

Sequências: a API só permite listar e gerenciar os contatos delas; criar,
editar e excluir a sequência em si não tem endpoint (só pelo painel).

Fora do escopo por escolha (não por limitação): Carteiras, Contas, Parceiros,
Webhooks, Campos personalizados como CRUD próprio. Cobri esses grupos porque formam um fluxo completo de agente de
atendimento; o resto tende a ser configuração feita por humano, não decisão
de IA em tempo de conversa.

Campos confirmados contra a collection oficial do Postman
(helena-api_postman_collection.json).

Casing da API (confirmado na collection):
  - Corpo de POST/PUT: camelCase
  - Parâmetros de query em GET: PascalCase
Inconsistente na própria API — não é escolha nossa.

Cada cliente autentica com o PRÓPRIO token, lido do header Authorization de
cada requisição MCP. O server não guarda credencial de tenant nenhuma.

Rodar:
    pip install fastmcp httpx
    export HELENA_BASE_URL="https://api.helena.run"
    python helena_mcp.py
"""

import os
from typing import Annotated, Any, Literal

import httpx
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from pydantic import Field

BASE_URL = os.environ.get("HELENA_BASE_URL", "https://api.helena.run")
ALLOW_WRITES = os.environ.get("HELENA_ALLOW_WRITES") == "1"

CORE = "/core"
CHAT = "/chat"
CRM = "/crm"

_api = httpx.AsyncClient(base_url=BASE_URL, timeout=30.0)
_upload = httpx.AsyncClient(timeout=120.0)  # sem header de auth da Helena — vai para outro host

mcp = FastMCP(
    name="helena",
    instructions=(
        "Acesso ao HelenaCRM: contatos, equipes, etiquetas, usuários, "
        "conversas, envio de mensagens, mensagens agendadas, sequências, "
        "chatbots e funil (painéis/cards). "
        "Confirme o contato e a conta corretos antes de qualquer envio ou "
        "alteração — a maioria das ações de escrita é irreversível."
    ),
)


class HelenaError(RuntimeError):
    pass


def _tenant_token() -> str:
    """Token do cliente da requisição MCP atual — nunca cacheado entre chamadas.

    get_http_headers() do FastMCP filtra headers sensíveis (Authorization,
    Cookie) por padrão. include_all=True é obrigatório aqui.
    """
    auth = get_http_headers(include_all=True).get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HelenaError(
            "Requisição sem credencial. Configure o header "
            "'Authorization: Bearer <seu-token-da-Helena>' no cliente MCP."
        )
    token = auth[7:].strip()
    if not token:
        raise HelenaError("Token vazio no header Authorization.")
    return token


def _mask(token: str) -> str:
    return f"{token[:6]}…{token[-4:]}" if len(token) > 12 else "…"


async def _req(method: str, path: str, **kw) -> Any:
    token = _tenant_token()
    headers = {**kw.pop("headers", {}), "Authorization": f"Bearer {token}"}
    r = await _api.request(method, path, headers=headers, **kw)

    if r.status_code in (401, 403):
        raise HelenaError(
            f"Token {_mask(token)} rejeitado em {path}. Endpoints de Contas e "
            "Parceiros exigem o Token de Parceiro (Admin > Personalizar > "
            "Integração), não o token de conta comum — este server não cobre "
            "esses endpoints."
        )
    if r.status_code == 429:
        raise HelenaError("Rate limit da Helena atingido para esta conta. Aguarde antes de repetir.")
    if r.is_error:
        raise HelenaError(f"{r.status_code} em {method} {path}: {r.text[:300]}")
    if not r.content:
        return None

    corpo = r.json()
    # O MCP exige que o retorno estruturado de uma tool seja um dict (ou None).
    # Vários GETs de listagem simples da Helena devolvem um array JSON "nu",
    # sem envelope — ex.: /core/v2/department, /core/v1/tag, /core/v1/agent,
    # /chat/v1/channel, /chat/v1/template. Isso quebrava a chamada com
    # "structured_content must be a dict or None". Embrulha em {"items": [...]}
    # para ficar consistente com o formato que os endpoints paginados já usam
    # (que devolvem dict e passam por aqui sem alteração).
    if isinstance(corpo, list):
        return {"items": corpo}
    return corpo


def _write_guard() -> None:
    if not ALLOW_WRITES:
        raise HelenaError("Operações de escrita estão desabilitadas neste server.")


def _clean(d: dict) -> dict:
    """Remove chaves com valor None para não sobrescrever campos na Helena com vazio."""
    return {k: v for k, v in d.items() if v is not None}




def _com_fields_mask(valores: dict[str, Any], mapa: dict[str, str]) -> dict[str, Any]:
    """Monta o padrão 'fields: [...]' que vários PUT da API exigem.

    Sem listar em `fields` quais atributos estão sendo atualizados, a API
    ignora o valor mesmo vindo preenchido no body.
    """
    if not valores:
        raise HelenaError("Nenhum campo informado para atualizar.")
    return {**valores, "fields": [mapa[k] for k in valores]}


TAMANHO_PAGINA_PADRAO = 100
LIMITE_PAGINAS_AUTO = 5


def _projetar_item(item: Any, campos: tuple[str, ...]) -> dict[str, Any]:
    """Retorna somente os campos úteis de um item, sem inventar valores."""
    if not isinstance(item, dict):
        return {"valor": item}
    return {campo: item[campo] for campo in campos if campo in item and item[campo] is not None}


def _projetar_items(resposta: Any, campos: tuple[str, ...]) -> Any:
    """Aplica uma projeção a uma resposta que contém uma lista em `items`.

    Alguns endpoints devolvem a lista direto (sem envelope `items`); nesse caso
    a lista é projetada item a item. Qualquer outro formato é devolvido intacto.
    """
    if isinstance(resposta, list):
        return {"items": [_projetar_item(item, campos) for item in resposta]}
    if not isinstance(resposta, dict) or not isinstance(resposta.get("items"), list):
        return resposta
    return {
        **{chave: valor for chave, valor in resposta.items() if chave != "items"},
        "items": [_projetar_item(item, campos) for item in resposta.get("items", [])],
    }


async def _listar_paginado(buscar_pagina) -> dict:
    """
    Auto-paginação: busca até LIMITE_PAGINAS_AUTO páginas de
    TAMANHO_PAGINA_PADRAO itens, parando antes se `hasMorePages` vier False.
    Agrega os itens de todas as páginas percorridas em uma resposta só —
    o modelo não precisa pedir página por página manualmente.

    `buscar_pagina` é uma função async que recebe o número da página (base 1)
    e devolve a resposta crua da API daquela página.
    """
    todos_itens: list[Any] = []
    ultima_resposta: dict = {}
    pagina_atual = 0
    for pagina_atual in range(1, LIMITE_PAGINAS_AUTO + 1):
        ultima_resposta = await buscar_pagina(pagina_atual)
        # CONFIRMAR: nome exato da chave da lista é "items" (confirmado em painéis)
        todos_itens.extend(ultima_resposta.get("items", []))
        if not ultima_resposta.get("hasMorePages"):
            break
    return {
        "items": todos_itens,
        "totalItems": ultima_resposta.get("totalItems"),
        "totalPages": ultima_resposta.get("totalPages"),
        "paginasPercorridas": pagina_atual,
        "buscaCompleta": not ultima_resposta.get("hasMorePages", False),
    }


async def _listar_paginado_projetado(buscar_pagina, campos: tuple[str, ...]) -> dict:
    """Auto-pagina e reduz cada item ao conjunto de campos da tool."""
    resposta = await _listar_paginado(buscar_pagina)
    return _projetar_items(resposta, campos)


CAMPOS_CONTATO = (
    "id", "name", "nameWhatsapp", "nameInstagram", "nameMessenger",
    "email", "phoneNumber", "phoneNumberFormatted", "instagram", "messengerId",
    "status", "origin", "annotation", "tags", "tagIds", "tagNames",
    "customFields", "portfolioIds", "portfolioNames", "createdAt", "updatedAt",
)
CAMPOS_EQUIPE = (
    "id", "companyId", "createdAt", "name", "distribuitionEnabled",
    "restrictionType", "distributionConfig",
)
CAMPOS_USUARIO = (
    "id", "userId", "name", "shortName", "email", "phoneNumber", "profile",
    "isOwner", "availability", "departments",
)
CAMPOS_CONVERSA = (
    "id", "status", "statusDescription", "title", "number", "type",
    "classification", "origin", "contactId", "contactDetails",
    "departmentId", "departmentDetails", "userId", "agentDetails",
    "channelId", "channelType", "channelDetails", "botId",
    "createdAt", "updatedAt", "startAt", "endAt", "firstResponseAt",
    "lastInteractionDate", "lastMessageText", "lastMessageIn", "lastMessageOut",
    "timeWait", "timeService", "unreadCount", "windowStatus",
)
CAMPOS_MENSAGEM = (
    "id", "sessionId", "text", "type", "direction", "origin", "status",
    "failedReason", "createdAt", "updatedAt", "timestamp", "readContactAt",
    "userId", "senderId", "templateId", "fileId", "filesIds", "refId", "details",
)
CAMPOS_CHATBOT = (
    "id", "key", "name", "type", "publishStatus", "channelIds",
    "defaultDepartmentId", "createdAt", "updatedAt",
)
CAMPOS_AGENDADA = (
    "id", "type", "status", "active", "scheduling", "failureReason",
    "sessionId", "contactId", "userId", "channelId", "departmentId",
    "templateId", "botId", "contact", "createdAt", "updatedAt",
)
CAMPOS_SEQUENCIA = (
    "id", "name", "status", "active", "enabled", "contactExecutingCount",
    "createdAt", "updatedAt",
)
CAMPOS_CONTATO_SEQUENCIA = ("id", "contactId", "phoneNumber", "status", "createdAt", "contact")
CAMPOS_PAINEL = (
    "id", "title", "key", "description", "type", "scope", "archived",
    "stepTitles", "departmentIds", "createdAt", "updatedAt",
)
CAMPOS_MOTIVO_PERDA = ("id", "name", "description")
CAMPOS_CARD = (
    "id", "number", "key", "title", "description", "status", "panelId",
    "panelTitle", "stepId", "stepTitle", "stepPhase", "responsibleUserId",
    "responsibleUser", "monetaryAmount", "isOverdue", "dueDate", "contacts",
    "contactIds", "tagIds", "customFields", "sessionId", "lostReason",
    "createdAt", "updatedAt",
)
CAMPOS_NOTA = ("id", "cardId", "text", "userId", "files", "createdAt", "updatedAt")
CAMPOS_CANAL = ("id", "identity", "number", "numberFormatted", "type", "active")
CAMPOS_MODELO = (
    "id", "name", "internalName", "status", "type", "text", "params",
    "channelId", "channelType", "categoryName", "active",
)


# --------------------------------------------------------------------------
# Contatos
# --------------------------------------------------------------------------


@mcp.tool
async def buscar_contato(
    telefone: Annotated[str, Field(description="Telefone com DDI e DDD, ex.: 5548999998888")],
) -> dict:
    """Busca um contato pelo número de telefone. Use antes de enviar mensagem."""
    resposta = await _req("GET", f"{CORE}/v1/contact/phonenumber/{telefone}")
    return _projetar_item(resposta, CAMPOS_CONTATO)


@mcp.tool
async def filtrar_contatos(
    texto: Annotated[str | None, Field(description="Busca textual livre (nome, email, telefone)")] = None,
    nome: str | None = None,
    telefone: str | None = None,
    email: str | None = None,
    etiquetas_id: Annotated[list[str] | None, Field(description="IDs de etiquetas")] = None,
) -> dict:
    """
    Filtra contatos. Prefira este endpoint à listagem crua quando houver critério.

    Pagina automaticamente: busca até 5 páginas de 100 contatos e agrega o
    resultado. Se `buscaCompleta` vier False na resposta, há mais contatos
    além dos retornados — refine o filtro para reduzir o total.
    """
    async def buscar_pagina(pagina: int) -> dict:
        body = _clean({
            "pageNumber": pagina, "pageSize": TAMANHO_PAGINA_PADRAO, "textFilter": texto,
            "name": nome, "phoneNumber": telefone, "email": email, "tagIds": etiquetas_id,
        })
        return await _req("POST", f"{CORE}/v1/contact/filter", json=body)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_CONTATO)


@mcp.tool
async def salvar_contato(
    nome: str,
    telefone: str,
    email: str | None = None,
    etiquetas_nome: Annotated[list[str] | None, Field(description="Nomes de etiquetas; criadas se não existirem")] = None,
    campos_personalizados: dict[str, Any] | None = None,
    atualizar_se_existir: Annotated[bool, Field(description="upsert por telefone/email")] = True,
) -> dict:
    """Cria ou atualiza um contato."""
    _write_guard()
    item = _clean({
        "name": nome, "phoneNumber": telefone, "email": email,
        "tagNames": etiquetas_nome, "customFields": campos_personalizados,
    })
    return await _req(
        "POST", f"{CORE}/v2/contact/batch",
        json={"items": [item], "options": {"upsert": atualizar_se_existir}},
    )


@mcp.tool
async def gerenciar_etiquetas_contato(
    contato_id: str,
    etiquetas_nome: Annotated[list[str] | None, Field(description="Nomes; criadas se não existirem")] = None,
    etiquetas_id: list[str] | None = None,
    operacao: Annotated[
        Literal["InsertIfNotExists", "Remove", "ReplaceAll"],
        Field(description="InsertIfNotExists adiciona sem duplicar; Remove tira; ReplaceAll substitui tudo"),
    ] = "InsertIfNotExists",
) -> dict:
    """Adiciona, remove ou substitui as etiquetas de um contato."""
    _write_guard()
    body = _clean({"tagNames": etiquetas_nome, "tagIds": etiquetas_id, "operation": operacao})
    return await _req("POST", f"{CORE}/v1/contact/{contato_id}/tags", json=body)


# --------------------------------------------------------------------------
# Etiquetas
# --------------------------------------------------------------------------


@mcp.tool
async def listar_etiquetas() -> dict:
    """Lista todas as etiquetas da conta. A API não expõe CRUD de etiquetas —
    elas são criadas implicitamente ao aplicar um nome novo em um contato."""
    return _projetar_items(await _req("GET", f"{CORE}/v1/tag"), ("id", "name"))


# --------------------------------------------------------------------------
# Equipes (departamentos)
# --------------------------------------------------------------------------


@mcp.tool
async def listar_equipes() -> dict:
    """
    Lista as equipes (departamentos) da conta.

    Retorna só id, companyId, createdAt e name de cada equipe — a API traz
    bem mais campos (agents, channels, distributionConfig etc.), mas isso é
    ruído para a maioria dos usos (ex.: escolher a equipe certa para
    transferir uma conversa). Use obter_equipe(equipe_id, incluir=[...])
    quando precisar desses detalhes de uma equipe específica.
    """
    resposta = await _req("GET", f"{CORE}/v2/department")
    return _projetar_items(resposta, CAMPOS_EQUIPE)


@mcp.tool
async def obter_equipe(
    equipe_id: str,
    incluir: Annotated[Literal["All", "Agents", "Channels"] | None, Field(description="Detalhes extras a incluir")] = None,
) -> dict:
    """Obtém uma equipe por ID, opcionalmente com agentes e/ou canais."""
    params = _clean({"includeDetails": incluir})
    return _projetar_item(
        await _req("GET", f"{CORE}/v1/department/{equipe_id}", params=params),
        CAMPOS_EQUIPE + ("description", "isDefault", "isPrivate", "agents", "channels"),
    )


@mcp.tool
async def criar_equipe(
    nome: str,
    padrao: Annotated[bool, Field(description="Se é a equipe padrão da conta")] = False,
) -> dict:
    """Cria uma equipe (departamento)."""
    _write_guard()
    return await _req("POST", f"{CORE}/v1/department", json={"name": nome, "isDefault": padrao})


@mcp.tool
async def atualizar_equipe(equipe_id: str, nome: str | None = None, padrao: bool | None = None) -> dict:
    """Atualiza nome e/ou flag de padrão de uma equipe."""
    _write_guard()
    valores = _clean({"name": nome, "isDefault": padrao})
    mapa = {"name": "Name", "isDefault": "IsDefault"}
    return await _req("PUT", f"{CORE}/v1/department/{equipe_id}", json=_com_fields_mask(valores, mapa))


@mcp.tool
async def atualizar_agentes_equipe(
    equipe_id: str,
    usuarios: Annotated[list[dict], Field(description="Cada item: {usuario_id, is_agent, is_supervisor}")],
    acao: Annotated[
        Literal["ReplaceAll", "Add", "Remove"],
        Field(description="ReplaceAll substitui a lista inteira; Add/Remove alteram incrementalmente"),
    ] = "ReplaceAll",
) -> dict:
    """Define quais usuários atendem (ou supervisionam) uma equipe."""
    _write_guard()
    items = [
        {"userId": u["usuario_id"], "isAgent": u.get("is_agent", True), "isSupervisor": u.get("is_supervisor", False)}
        for u in usuarios
    ]
    return await _req("PUT", f"{CORE}/v1/department/{equipe_id}/agents", json={"action": acao, "items": items})


# --------------------------------------------------------------------------
# Horário de Atendimento
# --------------------------------------------------------------------------


@mcp.tool
async def obter_horario_atendimento() -> dict:
    """Retorna o horário de atendimento configurado na conta. Somente leitura."""
    return await _req("GET", f"{CORE}/v1/company/officehours")


# --------------------------------------------------------------------------
# Usuários (agentes)
# --------------------------------------------------------------------------


@mcp.tool
async def listar_usuarios() -> dict:
    """Lista os usuários (agentes/atendentes) da conta."""
    return _projetar_items(await _req("GET", f"{CORE}/v1/agent"), CAMPOS_USUARIO)


@mcp.tool
async def obter_usuario(
    usuario_id: Annotated[str, Field(description="Campo `userId` de listar_usuarios (não o `id`)")],
) -> dict:
    """Obtém um usuário pelo userId."""
    return _projetar_item(await _req("GET", f"{CORE}/v1/agent/{usuario_id}"), CAMPOS_USUARIO)


@mcp.tool
async def criar_usuario(
    nome: str,
    email: str,
    telefone: str | None = None,
    perfil: Annotated[Literal["Admin", "Supervisor", "Agent"], Field(description="Nível de acesso")] = "Agent",
) -> dict:
    """Cria um usuário. Ele recebe convite por email para definir senha."""
    _write_guard()
    body = _clean({"name": nome, "email": email, "phoneNumber": telefone, "profile": perfil, "availability": "AVAILABLE"})
    return await _req("POST", f"{CORE}/v1/agent", json=body)


@mcp.tool
async def atualizar_usuario(
    usuario_id: str,
    nome: str | None = None,
    email: str | None = None,
    telefone: str | None = None,
    perfil: Literal["Admin", "Supervisor", "Agent"] | None = None,
) -> dict:
    """Atualiza dados cadastrais de um usuário."""
    _write_guard()
    valores = _clean({"name": nome, "email": email, "phoneNumber": telefone, "profile": perfil})
    mapa = {"name": "Name", "email": "Email", "phoneNumber": "PhoneNumber", "profile": "Profile"}
    return await _req("PUT", f"{CORE}/v1/agent/{usuario_id}", json=_com_fields_mask(valores, mapa))


@mcp.tool
async def alterar_status_usuario(
    usuario_id: str,
    status: Annotated[Literal["AVAILABLE", "AWAY", "OFFLINE"], Field(description="Disponibilidade do agente")],
) -> dict:
    """Altera a disponibilidade de um usuário (ex.: tirar de atendimento)."""
    _write_guard()
    return await _req("POST", f"{CORE}/v1/agent/{usuario_id}/status", json={"status": status})


@mcp.tool
async def logout_usuario(usuario_id: str) -> dict:
    """Força o logout de um usuário em todas as sessões ativas."""
    _write_guard()
    return await _req("POST", f"{CORE}/v1/agent/{usuario_id}/logout")


@mcp.tool
async def excluir_usuario(
    usuario_id: str,
    transferir_atendimentos_para: Annotated[str | None, Field(description="ID de outro usuário para herdar as conversas abertas")] = None,
) -> dict:
    """Exclui um usuário. IRREVERSÍVEL — confirme com o operador antes de chamar."""
    _write_guard()
    body: dict[str, Any] = {"sessionResolution": "COMPLETE" if not transferir_atendimentos_para else "TRANSFER"}
    if transferir_atendimentos_para:
        body["transferUserId"] = transferir_atendimentos_para
    return await _req("DELETE", f"{CORE}/v1/agent/{usuario_id}", json=body)


# --------------------------------------------------------------------------
# Conversas
# --------------------------------------------------------------------------

# Mantém valores usados pela integração anterior e acrescenta os estados
# documentados pela Helena, sem quebrar filtros já configurados no N8N.
STATUS_SESSAO = Literal[
    "UNDEFINED", "PENDING", "IN_PROGRESS", "FINISHED",
    "STARTED", "COMPLETED", "HIDDEN",
]


@mcp.tool
async def listar_conversas(
    status: STATUS_SESSAO | None = None,
    departamento_id: str | None = None,
    contato_id: str | None = None,
) -> dict:
    """
    Lista conversas de atendimento.

    Pagina automaticamente: busca até 5 páginas de 100 conversas e agrega o
    resultado. Se `buscaCompleta` vier False, refine os filtros.
    """
    async def buscar_pagina(pagina: int) -> dict:
        params = _clean({
            "Status": status, "DepartmentId": departamento_id, "ContactId": contato_id,
            "PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO,
        })
        return await _req("GET", f"{CHAT}/v2/session", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_CONVERSA)


@mcp.tool
async def ler_conversa(session_id: str, limite_mensagens: Annotated[int, Field(ge=1, le=100)] = 30) -> dict:
    """Retorna a conversa com o histórico recente de mensagens já mesclado."""
    sessao = await _req("GET", f"{CHAT}/v2/session/{session_id}")
    msgs = await _req("GET", f"{CHAT}/v1/session/{session_id}/message", params={"PageNumber": 1, "PageSize": limite_mensagens})
    return {
        "sessao": _projetar_item(sessao, CAMPOS_CONVERSA),
        "mensagens": _projetar_items(msgs, CAMPOS_MENSAGEM),
    }


@mcp.tool
async def transferir_conversa(
    session_id: str,
    departamento_id: Annotated[str | None, Field(description="ID da equipe de destino (obtido em listar_equipes). Obrigatório se não houver usuario_id.")] = None,
    usuario_id: Annotated[str | None, Field(description="ID do usuário de destino (obtido em listar_usuarios). Se informado, a transferência é para este usuário.")] = None,
) -> dict:
    """
    Transfere uma conversa para uma equipe OU para um usuário específico.

    - Para equipe: informe só departamento_id.
    - Para usuário: informe usuario_id (departamento_id é opcional).
    """
    _write_guard()
    if not departamento_id and not usuario_id:
        raise HelenaError("Informe departamento_id (transferir para equipe) ou usuario_id (transferir para usuário).")
    body = _clean({
        "type": "USER" if usuario_id else "DEPARTMENT",
        "newDepartmentId": departamento_id,
        "newUserId": usuario_id,
    })
    return await _req("PUT", f"{CHAT}/v1/session/{session_id}/transfer", json=body)


@mcp.tool
async def concluir_conversa(session_id: str) -> dict:
    """Marca uma conversa como concluída."""
    _write_guard()
    return await _req("PUT", f"{CHAT}/v1/session/{session_id}/complete")


@mcp.tool
async def salvar_nota_interna(session_id: str, texto: str) -> dict:
    """Registra uma nota interna na conversa (não visível ao contato)."""
    _write_guard()
    return await _req("POST", f"{CHAT}/v1/session/{session_id}/note", json={"text": texto})


# --------------------------------------------------------------------------
# Envio
# --------------------------------------------------------------------------


@mcp.tool
async def enviar_texto(
    destinatario: str,
    texto: str,
    canal_origem: Annotated[str, Field(description="Número do canal de origem (campo `number` de listar_canais)")],
    departamento_id: str | None = None,
) -> dict:
    """
    Envia uma mensagem de texto no WhatsApp. IRREVERSÍVEL.
    Fora da janela de 24h, exige modelo aprovado — use enviar_modelo.
    """
    _write_guard()
    body: dict[str, Any] = {"from": canal_origem, "to": destinatario, "text": texto}
    if departamento_id:
        body["options"] = {"department": {"id": departamento_id}}
    return await _req("POST", f"{CHAT}/v1/send/text", json=body)


@mcp.tool
async def enviar_modelo(
    destinatario: str,
    template_id: str,
    canal_origem: Annotated[str, Field(description="Número do canal de origem (campo `number` de listar_canais)")],
    parametros: dict[str, str] | None = None,
    file_id_ou_url: str | None = None,
) -> dict:
    """Envia um modelo aprovado. Necessário para iniciar conversa no WhatsApp."""
    _write_guard()
    body = _clean({"from": canal_origem, "to": destinatario, "templateId": template_id, "parameters": parametros, "fileIdOrUrl": file_id_ou_url})
    return await _req("POST", f"{CHAT}/v1/send/template", json=body)


@mcp.tool
async def subir_arquivo(
    nome_arquivo: str,
    url_origem: str,
    tipo: Literal["UNDEFINED", "PDF", "EXCEL", "WORD", "IMAGE", "AUDIO", "VIDEO", "DOCUMENT"] = "UNDEFINED",
    mime_type: str | None = None,
) -> dict:
    """Sobe um arquivo (baixado de url_origem) e devolve o FileId reutilizável em envios."""
    _write_guard()
    origem = await _upload.get(url_origem)
    origem.raise_for_status()
    conteudo = origem.content

    etapa1 = await _req("GET", f"{CORE}/v2/file", params=_clean({"Type": tipo, "Name": nome_arquivo, "MimeType": mime_type}))
    upload_url = etapa1.get("url") or etapa1.get("uploadUrl") or etapa1.get("Url")  # CONFIRMAR nome do campo
    temp_file_id = etapa1.get("tempFileId") or etapa1.get("TempFileId")
    if not upload_url or not temp_file_id:
        raise HelenaError(f"Resposta de GET /v2/file em formato inesperado: {etapa1!r}.")

    put = await _upload.put(upload_url, content=conteudo, headers={"Content-Type": mime_type} if mime_type else {})
    put.raise_for_status()
    return await _req("POST", f"{CORE}/v2/file", json={"tempFileId": temp_file_id})


@mcp.tool
async def status_mensagem(mensagem_id: str) -> dict:
    """Consulta o status de entrega de uma mensagem enviada."""
    return _projetar_item(
        await _req("GET", f"{CHAT}/v1/send/message/{mensagem_id}"),
        ("id", "status", "sessionId", "failedReason", "waitReply", "senderId", "createdAt", "updatedAt"),
    )


# --------------------------------------------------------------------------
# Chatbots
# --------------------------------------------------------------------------


@mcp.tool
async def listar_chatbots(
    nome: str | None = None,
    canal_id: list[str] | None = None,
    status_publicacao: Annotated[list[str] | None, Field(description="Ex.: PUBLISHED, DRAFT — confirmar valores na doc")] = None,
) -> dict:
    """Lista os chatbots configurados na conta. Pagina automaticamente (até 5 páginas de 100)."""
    async def buscar_pagina(pagina: int) -> dict:
        params = _clean({
            "Name": nome, "ChannelIds": canal_id, "PublishStatuses": status_publicacao,
            "PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO,
        })
        return await _req("GET", f"{CHAT}/v1/chatbot", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_CHATBOT)


@mcp.tool
async def enviar_chatbot(
    bot_key: Annotated[str, Field(description="ID do chatbot, obtido em listar_chatbots")],
    destinatario: str,
    session_id: Annotated[str | None, Field(description="Para disparar dentro de uma conversa existente")] = None,
    forcar_inicio: Annotated[bool, Field(description="Inicia mesmo se já houver bot ou atendimento em andamento")] = False,
) -> dict:
    """Dispara um chatbot para um contato. Processamento assíncrono."""
    _write_guard()
    body = _clean({
        "botKey": bot_key, "to": destinatario, "sessionId": session_id,
        "options": {"forceStartSession": forcar_inicio} if forcar_inicio else None,
    })
    return await _req("POST", f"{CHAT}/v1/chatbot/send", json=body)


# --------------------------------------------------------------------------
# Mensagens Agendadas 
# --------------------------------------------------------------------------

DETALHES_AGENDADA = Literal["Contact", "Channel", "User", "Department", "Template", "Chatbot"]
STATUS_AGENDADA = Literal["SCHEDULED", "PROCESSED", "SENT", "DELIVERED", "READ", "CANCELED", "FAILED"]


@mcp.tool
async def criar_mensagem_agendada(
    destinatario: Annotated[str, Field(description="Telefone do destinatário com DDI e DDD")],
    agendar_para: Annotated[str, Field(description="Data/hora do envio em ISO 8601 com offset, ex.: 2026-10-30T09:00:00-03:00")],
    tipo: Annotated[Literal["TEMPLATE", "CHATBOT"], Field(description="TEMPLATE exige template_id; CHATBOT exige bot_key")] = "TEMPLATE",
    canal_telefone: Annotated[str | None, Field(description="Telefone do canal de envio cadastrado na conta")] = None,
    template_id: str | None = None,
    bot_key: Annotated[str | None, Field(description="Chave do chatbot, obtida em listar_chatbots")] = None,
    parametros: dict[str, str] | None = None,
    file_url: Annotated[str | None, Field(description="URL pública de arquivo a anexar")] = None,
    file_id: Annotated[str | None, Field(description="FileId obtido em subir_arquivo")] = None,
    departamento_id: str | None = None,
    departamento_nome: str | None = None,
    ocultar_sessao: Annotated[bool | None, Field(description="Mantém a sessão oculta (padrão da API: false)")] = None,
) -> dict:
    """Agenda o envio de um modelo (TEMPLATE) ou o disparo de um chatbot (CHATBOT) para uma data futura."""
    _write_guard()
    if tipo == "TEMPLATE" and not template_id:
        raise HelenaError("tipo TEMPLATE exige template_id.")
    if tipo == "CHATBOT" and not bot_key:
        raise HelenaError("tipo CHATBOT exige bot_key.")
    body = _clean({
        "from": canal_telefone, "to": destinatario, "type": tipo, "scheduling": agendar_para,
        "templateId": template_id, "botKey": bot_key, "hiddenSession": ocultar_sessao,
        "department": _clean({"id": departamento_id, "name": departamento_nome}) or None,
        "templateParams": _clean({"parameters": parametros, "fileUrl": file_url, "fileId": file_id}) or None,
    })
    return await _req("POST", f"{CHAT}/v1/scheduled-message", json=body)


@mcp.tool
async def listar_mensagens_agendadas(
    status: STATUS_AGENDADA | None = None,
    tipo: Literal["TEMPLATE", "CHATBOT"] | None = None,
    canal: Annotated[str | None, Field(description="ID ou telefone do canal")] = None,
    destinatario: Annotated[str | None, Field(description="ID ou telefone do destinatário")] = None,
    usuario: Annotated[str | None, Field(description="ID ou nome do usuário")] = None,
    equipe: Annotated[str | None, Field(description="ID ou nome da equipe")] = None,
    agendada_depois_de: Annotated[str | None, Field(description="ISO 8601, em UTC")] = None,
    agendada_antes_de: Annotated[str | None, Field(description="ISO 8601, em UTC")] = None,
    incluir: Annotated[list[DETALHES_AGENDADA] | None, Field(description="Detalhes extras na resposta")] = None,
) -> dict:
    """
    Lista mensagens agendadas com filtros opcionais.

    Pagina automaticamente: busca até 5 páginas de 100 itens e agrega o
    resultado. Se `buscaCompleta` vier False, refine os filtros.
    """
    async def buscar_pagina(pagina: int) -> dict:
        params = _clean({
            "Status": status, "Type": tipo, "From": canal, "To": destinatario,
            "User": usuario, "Department": equipe, "IncludeDetails": incluir,
            "ScheduledAt.After": agendada_depois_de, "ScheduledAt.Before": agendada_antes_de,
            "PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO,
        })
        return await _req("GET", f"{CHAT}/v1/scheduled-message", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_AGENDADA)


@mcp.tool
async def obter_mensagem_agendada(
    mensagem_agendada_id: str,
    incluir: Annotated[list[DETALHES_AGENDADA] | None, Field(description="Detalhes extras na resposta")] = None,
) -> dict:
    """Consulta uma mensagem agendada por ID: data, status, motivo de falha, template e contato."""
    params = _clean({"includeDetails": incluir})
    return _projetar_item(
        await _req("GET", f"{CHAT}/v1/scheduled-message/{mensagem_agendada_id}", params=params),
        CAMPOS_AGENDADA + ("contact", "channel", "user", "department", "template", "chatbot"),
    )


# --------------------------------------------------------------------------
# Sequências
# --------------------------------------------------------------------------


@mcp.tool
async def listar_sequencias(
    nome: str | None = None,
    contato_id: Annotated[str | None, Field(description="Só sequências em que este contato está")] = None,
    incluir: Annotated[
        list[Literal["ContactExecutingCount", "ExecutionStats"]] | None,
        Field(description="Detalhes extras: contagem de contatos em execução e estatísticas"),
    ] = None,
) -> dict:
    """Lista as sequências da conta. Pagina automaticamente (até 5 páginas de 100)."""
    async def buscar_pagina(pagina: int) -> dict:
        params = _clean({
            "Name": nome, "ContactId": contato_id, "IncludeDetails": incluir,
            "PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO,
        })
        return await _req("GET", f"{CHAT}/v1/sequence", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_SEQUENCIA)


@mcp.tool
async def listar_contatos_sequencia(
    sequencia_id: str,
    nome: str | None = None,
    contato_id: str | None = None,
    telefone: str | None = None,
    incluir_detalhes_contato: Annotated[bool, Field(description="Traz nome, telefone, email etc. de cada contato")] = False,
) -> dict:
    """Lista os contatos de uma sequência. Pagina automaticamente (até 5 páginas de 100)."""
    async def buscar_pagina(pagina: int) -> dict:
        params = _clean({
            "Name": nome, "ContactId": contato_id, "PhoneNumber": telefone,
            "IncludeDetails": ["ContactDetails"] if incluir_detalhes_contato else None,
            "PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO,
        })
        return await _req("GET", f"{CHAT}/v2/sequence/{sequencia_id}/contact", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_CONTATO_SEQUENCIA)


@mcp.tool
async def adicionar_contato_sequencia(
    sequencia_id: str,
    contato_id: str | None = None,
    telefone: Annotated[str | None, Field(description="Alternativa ao contato_id, ex.: +5511999998888")] = None,
) -> dict:
    """Adiciona um contato a uma sequência, que passa a disparar as mensagens dela. Informe contato_id ou telefone."""
    _write_guard()
    if not contato_id and not telefone:
        raise HelenaError("Informe contato_id ou telefone.")
    body = _clean({"contactId": contato_id, "phoneNumber": telefone})
    return await _req("POST", f"{CHAT}/v1/sequence/{sequencia_id}/contact", json=body)


@mcp.tool
async def adicionar_contatos_sequencia_lote(
    sequencia_id: str,
    contato_ids: list[str] | None = None,
    telefones: Annotated[list[str] | None, Field(description="Telefones sem contato cadastrado têm o contato criado")] = None,
) -> dict:
    """Adiciona vários contatos a uma sequência de uma vez. Informe contato_ids e/ou telefones."""
    _write_guard()
    if not contato_ids and not telefones:
        raise HelenaError("Informe contato_ids ou telefones.")
    body = _clean({"contactIds": contato_ids, "phoneNumbers": telefones})
    return await _req("POST", f"{CHAT}/v1/sequence/{sequencia_id}/contact/batch", json=body)


@mcp.tool
async def remover_contato_sequencia(
    sequencia_id: str,
    contato_id: str | None = None,
    telefone: Annotated[str | None, Field(description="Alternativa ao contato_id, ex.: +5511999998888")] = None,
) -> dict:
    """Remove um contato de uma sequência, impedindo disparos futuros. Informe contato_id ou telefone."""
    _write_guard()
    if not contato_id and not telefone:
        raise HelenaError("Informe contato_id ou telefone.")
    body = _clean({"contactId": contato_id, "phoneNumber": telefone})
    return await _req("DELETE", f"{CHAT}/v1/sequence/{sequencia_id}/contact", json=body)


@mcp.tool
async def remover_contatos_sequencia_lote(
    sequencia_id: str,
    contato_ids: list[str] | None = None,
    telefones: Annotated[list[str] | None, Field(description="Ex.: ['+5511999998888']")] = None,
) -> dict:
    """Remove vários contatos de uma sequência de uma vez. Informe contato_ids e/ou telefones."""
    _write_guard()
    if not contato_ids and not telefones:
        raise HelenaError("Informe contato_ids ou telefones.")
    body = _clean({"contactIds": contato_ids, "phoneNumbers": telefones})
    return await _req("DELETE", f"{CHAT}/v1/sequence/{sequencia_id}/contact/batch", json=body)


# --------------------------------------------------------------------------
# Painéis
# --------------------------------------------------------------------------


@mcp.tool
async def listar_paineis(
    tipo: Annotated[Literal["MANAGEMENT", "SALES"] | None, Field(description="CONFIRMAR lista completa de valores na doc")] = None,
) -> dict:
    """Lista os painéis (funis) da conta. Pagina automaticamente (até 5 páginas de 100)."""
    async def buscar_pagina(pagina: int) -> dict:
        params = _clean({"Type": tipo, "PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO})
        return await _req("GET", f"{CRM}/v2/panel", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_PAINEL)


@mcp.tool
async def obter_painel(
    painel_id: str,
    incluir: Annotated[
        list[Literal["Tags", "Steps", "StepsFields", "StepsCardCount", "Cards"]] | None,
        Field(description="Detalhes extras a incluir na resposta. Sem isso, a API devolve só os dados básicos do painel."),
    ] = None,
) -> dict:
    """Obtém um painel por ID. Passe incluir=['Steps'] para trazer as etapas junto."""
    params = _clean({"IncludeDetails": incluir})
    return _projetar_item(
        await _req("GET", f"{CRM}/v1/panel/{painel_id}", params=params),
        CAMPOS_PAINEL + ("tags", "steps", "stepsFields", "stepsCardCount", "cards"),
    )


@mcp.tool
async def listar_motivos_perda(painel_id: str) -> dict:
    """Lista os motivos de perda de um painel do tipo SALES (outros tipos dão erro). Pagina automaticamente."""
    async def buscar_pagina(pagina: int) -> dict:
        params = {"PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO}
        return await _req("GET", f"{CRM}/v1/panel/{painel_id}/lost-reason", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_MOTIVO_PERDA)


# --------------------------------------------------------------------------
# Cards
# --------------------------------------------------------------------------


@mcp.tool
async def listar_cards(
    painel_id: Annotated[str, Field(description="Obrigatório — use listar_paineis")],
    etapa_id: str | None = None,
    responsavel_id: str | None = None,
    texto: str | None = None,
    status: Annotated[list[Literal["OPEN", "WON", "LOST"]] | None, Field(description="CONFIRMAR se há outros valores além destes")] = None,
) -> dict:
    """Lista cards de um painel do funil. Pagina automaticamente (até 5 páginas de 100)."""
    async def buscar_pagina(pagina: int) -> dict:
        params = _clean({
            "PanelId": painel_id, "StepId": etapa_id, "ResponsibleUserId": responsavel_id,
            "TextFilter": texto, "Statuses": status, "PageNumber": pagina, "PageSize": TAMANHO_PAGINA_PADRAO,
        })
        return await _req("GET", f"{CRM}/v2/panel/card", params=params)

    return await _listar_paginado_projetado(buscar_pagina, CAMPOS_CARD)


@mcp.tool
async def criar_card(
    etapa_id: Annotated[str, Field(description="ID da etapa inicial — pegue em obter_painel")],
    titulo: str,
    descricao: str | None = None,
    responsavel_id: str | None = None,
    valor_monetario: float | None = None,
    contato_ids: list[str] | None = None,
) -> dict:
    """Cria um card em uma etapa do funil."""
    _write_guard()
    body = _clean({
        "stepId": etapa_id, "title": titulo, "description": descricao,
        "responsibleUserId": responsavel_id, "monetaryAmount": valor_monetario, "contactIds": contato_ids,
    })
    return await _req("POST", f"{CRM}/v2/panel/card", json=body)


@mcp.tool
async def atualizar_card(
    card_id: str,
    etapa_id: str | None = None,
    titulo: str | None = None,
    responsavel_id: str | None = None,
    valor_monetario: float | None = None,
    status: Literal["OPEN", "WON", "LOST"] | None = None,
) -> dict:
    """Atualiza campos de um card. Passe só os campos que quer mudar."""
    _write_guard()
    valores = _clean({
        "stepId": etapa_id, "title": titulo, "responsibleUserId": responsavel_id,
        "monetaryAmount": valor_monetario, "status": status,
    })
    mapa = {"stepId": "StepId", "title": "Title", "responsibleUserId": "ResponsibleUserId", "monetaryAmount": "MonetaryAmount", "status": "Status"}
    return await _req("PUT", f"{CRM}/v3/panel/card/{card_id}", json=_com_fields_mask(valores, mapa))


@mcp.tool
async def listar_anotacoes_card(card_id: str) -> dict:
    """Lista as anotações de um card."""
    return _projetar_items(
        await _req("GET", f"{CRM}/v1/panel/card/{card_id}/note"),
        CAMPOS_NOTA,
    )


@mcp.tool
async def adicionar_anotacao_card(card_id: str, texto: str) -> dict:
    """Adiciona uma anotação a um card."""
    _write_guard()
    return await _req("POST", f"{CRM}/v1/panel/card/{card_id}/note", json={"text": texto})


# --------------------------------------------------------------------------
# Metadados auxiliares
# --------------------------------------------------------------------------


@mcp.tool
async def listar_canais() -> dict:
    """Lista os canais de atendimento (WhatsApp, Instagram etc.) da conta."""
    return _projetar_items(await _req("GET", f"{CHAT}/v1/channel"), CAMPOS_CANAL)


@mcp.tool
async def listar_modelos_mensagem() -> dict:
    """Lista os modelos (templates) de mensagem aprovados, usados em enviar_modelo."""
    return _projetar_items(await _req("GET", f"{CHAT}/v1/template"), CAMPOS_MODELO)


if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
