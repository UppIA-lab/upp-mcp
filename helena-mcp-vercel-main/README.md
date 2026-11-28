# Server MCP Helena — deploy na Vercel

## Estrutura

```
app.py            # entrypoint ASGI que a Vercel detecta
helena_mcp.py     # o server MCP (tools)
requirements.txt
vercel.json
```

## Deploy

```bash
npm i -g vercel
vercel login
vercel            # preview
vercel --prod
```

## Variáveis de ambiente

Configure no dashboard (Settings > Environment Variables) ou via CLI:

```bash
vercel env add HELENA_BASE_URL
vercel env add HELENA_ALLOW_WRITES   # "1" só quando tiver testado em sandbox
```

Não configure `HELENA_TOKEN`. O token é de cada cliente e chega no header
`Authorization` de cada requisição.

## Respostas otimizadas para agentes

As tools de consulta aplicam uma camada de projeção antes de devolver os
dados ao cliente MCP. Listagens retornam somente campos operacionais
(identificadores, nomes, status, datas e relacionamentos necessários), além
dos metadados de paginação. Os campos foram conferidos contra
`Relatorio_Helena_Api.md.md`, mantido como referência local da API. Detalhes
opcionais solicitados por `incluir` continuam disponíveis, mas campos técnicos
e não utilizados são removidos.

As tools de escrita mantêm o retorno da API para preservar a confirmação da
operação. Para adicionar um campo relevante a uma consulta, atualize a
constante `CAMPOS_*` correspondente em `helena_mcp.py`.

## Testar antes de subir

```bash
pip install -r requirements.txt
uvicorn app:app --port 8000
npx @modelcontextprotocol/inspector    # aponte para http://localhost:8000/mcp
```

Rodar por `uvicorn` local reproduz o mesmo caminho de código da Vercel
(mesmo app ASGI), mas NÃO reproduz o serverless: cold start, timeout e
troca de instância entre requisições só aparecem no deploy.

## Configuração no cliente MCP

```
url:     https://<seu-projeto>.vercel.app/mcp
headers: { "Authorization": "Bearer pn_<token-do-cliente>" }
```
