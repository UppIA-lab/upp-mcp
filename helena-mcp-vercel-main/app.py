"""
Entrypoint para o runtime Python da Vercel.

A Vercel procura uma variável de topo chamada `app` que seja uma aplicação
ASGI. `mcp.http_app()` devolve exatamente isso (um app Starlette), então o
server MCP roda como Vercel Function sem adaptador.

stateless_http=True é obrigatório aqui: em serverless, cada requisição pode
cair numa instância diferente, então não existe sessão MCP persistente entre
chamadas. Sem isso o cliente recebe erro de sessão inválida na segunda
requisição.
"""

from helena_mcp import mcp

app = mcp.http_app(path="/mcp", stateless_http=True)
