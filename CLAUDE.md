# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

`AGENTS.md` holds the same guidance for other agents — keep the two in sync when architecture or rules change.

## Estado atual — leia antes de mexer (2026-09-21)

**Um build só** para Free e Pro. O Pro é uma **assinatura** ($15/mês ou $120/ano)
que destrava as **máquinas por SSH**, e o código disso **não está neste
repositório**: é um módulo baixado pela conta que pagou.

### Os dois repositórios

| | Caminho local | Remote | O que tem |
|---|---|---|---|
| **Este** (o app, MIT) | `HDSeagate/Projects/Model-Serving-Framework` | `Ga0512/SursumAI` | o app inteiro, igual para todo mundo, com os **encaixes** do Pro (`pro_hooks`) vazios |
| **Pro** (privado) | `HDSeagate/Projects/SursumAI-Pro` | `sursumai/SursumAI-Pro` | só o **módulo** `sursumai_pro/` (SSH, túneis, rotas `/machines`, a interface da aba), o **Worker** `infra/worker/` (conta + Stripe) e `tools/` (chave e build do módulo) |

O repositório Pro **não** é mais cópia do app e não faz merge deste. Tem o
próprio `CLAUDE.md`.

### Como o Pro chega no cliente

1. Todo mundo instala o mesmo app (`install.sh`, este repositório).
2. **Go Pro** no dashboard → sursum.ai (o Worker): login com GitHub, Stripe
   Checkout em assinatura, e a página da conta cria um token `sursum_pat_…`.
3. O token vai no dashboard → `core/account.py` pergunta `POST /entitlement`
   e recebe uma resposta **assinada (Ed25519)** e datada, guardada em
   `~/.sursumai/account.json` (0600) e renovada uma vez por dia.
4. Sendo Pro, `core/promodule.py` baixa `GET /module` (tarball **assinado**),
   confere a assinatura **antes** de desempacotar, extrai em `~/.sursumai/pro/`
   e chama `register()` do módulo — **sem reiniciar**. A interface da aba é
   servida pelo módulo (`/pro/ui.js`, `/pro/ui.css`), não está em `web/`.

Chave pública: `core/account.py` (`PUBLIC_KEY_HEX`). A privada existe só em
`~/.config/sursumai-signing/` (fora de qualquer repositório) e como secret no
Cloudflare. **Nunca** gerar outra: todo install confia nesta.

### Regras que saíram de testes reais e não podem regredir

- **Token revogado é diferente de servidor fora do ar.** O 401 marca
  `token_invalid` em `~/.sursumai/account.json` e o dashboard avisa, enquanto o
  Pro continua valendo até o entitlement expirar. Sem isso o módulo Pro parava
  de atualizar em silêncio e o Pro sumia três semanas depois sem explicação —
  achado testando numa A40 de verdade.
- **Nosso servidor fora do ar nunca tira o Pro de quem pagou**: a resposta
  assinada vale até 30 dias e o refresh falha calado. **Reembolso e cancelamento
  funcionam**: no próximo refresh a resposta vem `free`, e o módulo checa Pro
  **a cada requisição** (402), sem esperar reinício.
- **Nunca guardar no banco a ponta local de um túnel** (as portas mudam a cada
  start; já mandou chat para o serviço errado numa GPU real). O banco guarda o
  endereço que o agent reporta (`remote_endpoint`) e `db.ENDPOINT_RESOLVER`
  resolve na leitura; ler um deploy nunca abre túnel.
- Sem o Pro, pedir outra máquina é recusado **na API** (402), não só escondido.
- Módulo baixado é **verificado antes de tocar o disco**, e nenhum membro do
  tar escapa da pasta (absoluto, `..`, symlink).

### Testes de ponta a ponta já feitos

- Máquinas por SSH numa GPU de verdade (pod RunPod, RTX PRO 4500).
- O fluxo de pagamento inteiro: Worker no runtime real (`wrangler dev`), Stripe
  em modo de teste real, app ativando o Pro com token, reinício, cancelamento.

### No ar (beta, v1.0.0)

Domínio próprio, tudo na Cloudflare: **`sursumai.com`** é a landing (Pages) e
**`app.sursumai.com`** é o serviço de conta (Worker `sursumai`). O endereço
antigo `sursumai.sursumai-beta.workers.dev` **continua no ar de propósito**: ele
está gravado em todo app instalado antes da v1.0.12, e essas máquinas só
aprendem o novo quando atualizam — nunca desligue sem olhar quantas ainda
perguntam por lá. A Stripe está em **modo live** (produto, preços e portal
criados por `tools/stripe_setup.sh`; cupons de um mês, só no checkout mensal).

Fora isso: pool com modelos em máquinas diferentes (nunca testado) e
screenshots com a aba Machines.

## Regra crítica

**Nunca executar comandos silenciosamente.** Pergunta do usuário → responder com texto. Só rodar comandos quando pedido explicitamente ("roda", "builda", "instala").

README, docs e mensagens de commit em **português (pt-BR)**. O código, a API e a UI ficam em inglês.

## Princípio de produto (não-negociável)

O usuário-alvo é **non-engineer**. A régua: *"clona, entra no WSL se estiver no Windows, roda o `start.sh`. Pronto."* Isso decide o design:

- Uma única ação sobe tudo — nada de "crie venv", "rode 3 processos", "sete keys".
- Zero conhecimento de infra: GPU detectada sozinha (vLLM se NVIDIA + Docker, `llama-server` caso contrário), portas e keys resolvidas e escondidas.
- Decisões técnicas ficam automáticas na UI, não expostas como toggle.
- Erros em linguagem humana, nunca stacktrace ou `AgentError`.
- Instalador entrega tudo embutido e invisível (venv, deps, binário llama, docker).

## Comandos

```bash
bash start.sh   # sobe os 3 processos; persistente, NÃO apaga sursumai.db
bash setup.sh   # venv + deps (start.sh chama sozinho no primeiro run)

python -m pytest                       # toda a suíte
python -m pytest tests/test_spec.py    # um arquivo
python -m pytest -k relabel            # um teste (deps: requirements-dev.txt)

# processos individuais, para debug
.venv/bin/python -m uvicorn agent.app:app --port 8010
.venv/bin/python -m uvicorn central.app:app --port 8001
.venv/bin/python web/server.py --port 3000
```

- Logs dos serviços: `/tmp/opencode/{agent,central,web}.log`. Logs de deploy: `sursumai-logs/`.
- Testes em `tests/` (pytest, 266 funções / ~349 casos com parametrize): `Spec`, portas, auth/hashes, API do central (auth + propriedade dos dados), router (ladder/modos/stage), `executor_llama` (resolução de modelo, GGUF, command lines), contrato agent↔central, streaming, e um e2e do router contra servidores HTTP/SSE de verdade (`test_router_e2e.py`, modelos falsos em sockets reais). CI em `.github/workflows/tests.yml` roda pytest (3.10 e 3.12), `bash -n` + shellcheck e `node --check`. Não há linter nem typecheck de Python.
- **Porta 8000 pertence a outro projeto** (`omnihunter-process-images`) — nunca usar.
- Ambiente é Linux/WSL (scripts assumem `bash`, `/tmp`, `setsid`). Rodar do WSL, não do PowerShell.

## Arquitetura

```
web/server.py (3000, estático + proxy /api) ──► central/app.py (8001) ──► agent/app.py (8010)
                                                     │                          │
                                              central/db.py              agent/executor.py       (vLLM via docker)
                                              (SQLite: users, sessions,  agent/executor_llama.py (llama-server)
                                               deploys, metrics, pools,
                                               router_sessions, router_log)
```

- **Central (8001)** — dono do DB, auth, métricas e decisões. Nunca executa processo de modelo; fala com o agent por `central/agent_client.py` (header `X-Agent-Key`).
- **Agent (8010)** — só executa. Escolhe o executor por `spec.runtime` (`vllm` | `llama`). Autentica com `X-Agent-Key` (ver *Auth e segredos*).
- **Web (3000)** — `http.server` estático com proxy `/api` para o central. Quatro scripts vanilla, sem build, que dividem globais de propósito: `web/app.js` (sessão, navegação por hash `#/deployments/<id>/logs`, conta, ajudantes), `web/deployments.js` (lista, Overview, página do deploy com abas), `web/wizard.js` (deploy em passos Model → Where → Settings → Review, catálogo, quantização, tuning) e `web/workspace.js` (Playground, Router, API keys, Settings). O token fica em `localStorage` (`sg_token`).
- **Site público (`site/`)** — landing, preços (Free / Pro $15 por mês ou $120 por ano) e instalação, hospedado à parte (Cloudflare Pages, Vercel). **Não** faz parte do app: o `localhost:3000` abre direto no login, porque quem abre ele já instalou. `site/` e `bench/` têm `export-ignore` e não vão no tarball do release.
- **`core/spec.py`** — `Spec` é o contrato central/agent: valida runtime, portas 9000-9099, gpu_memory_utilization, etc. Trafega como dict (`to_dict`/`from_dict`) em toda chamada de deploy.

### Ciclo de vida de um deploy

`checking` (preflight no agent — aborta se algum check falhar) → `provisioning` → `healthy` | `failed`; `redeploying` para re-subida. O central roda `_reconcile_loop` a cada 10s: deploy `healthy` cujo processo/container sumiu no agent vira `failed`. O reconcile de startup cobre órfãos em `provisioning`/`redeploying`.

### Runtimes

- **vLLM (híbrido também)** — docker `vllm/vllm-openai:v0.21.0` quando há Docker; **sem Docker, roda o `vllm` que já estiver instalado na máquina** (`executor.vllm_here()` → `vllm serve`, processo nativo com pid em `sursumai-logs/<id>.vllm.pid`). Um pod da RunPod **é** um container, então Docker lá dentro não é opção — mas a imagem costuma trazer o vLLM. Docker ganha quando os dois existem: na imagem, CUDA e PyTorch já vêm casados. Sem nenhum dos dois, o preflight recusa com uma frase. Rejeita repo GGUF-only (precisa de safetensors). O `/capabilities` do agent informa `vllm`, e o modal só desabilita o card quando faltam os dois.
- **Olhar antes de baixar** (`agent/runtimes.py`). Pod alugado quase nunca é vazio: costuma trazer PyTorch e às vezes o próprio vLLM. `report()` diz o que existe (vLLM e onde, torch + CUDA, driver, disco livre) e `vllm_command()` prefere nesta ordem: o `vllm` do PATH, o do Python da máquina, e por último o nosso. `install()` só roda **quando o usuário pede** — 8 GB e minutos — e vai para um venv nosso (`~/sursumai/vllm-venv`, versão pinada): `pip install vllm` por cima do torch que o pod pina é como se quebra uma máquina que funcionava. Settings mostra o quadro e oferece o botão só quando há GPU, não há Docker nem vLLM, e há disco.
- **llama-server (híbrido)** — com NVIDIA (`nvidia-smi`): docker `ghcr.io/ggml-org/llama.cpp:server-cuda`. Sem NVIDIA: binário nativo do release oficial **pinado** (`BIN_VERSION`, sha256 conferido via GitHub API) baixado em `llama-bin/`. Detecta `libcuda` para build CUDA nativa sem Docker. A imagem é a **`:server-cuda`** (a `:server` é só-CPU: com ela o card ficava em 0 MiB) e o comando leva **`-ngl auto`**, nunca um número fixo — `auto` deixa o `--fit` do llama.cpp dividir entre GPU e CPU um modelo maior que a VRAM, e um número fixo desliga isso. `--cache-ram` é limitado a 1/8 da RAM: o padrão de 8 GB é maior que o WSL e o servidor morria por OOM sob tráfego contínuo.
- GGUF vai para `llama-models/<org>--<model>/`, magic bytes `GGUF` validados. VLM detectado por `mmproj-*.gguf`.
- Quantização escolhida como `org/nome:Q4_K_S` (o mesmo formato do `-hf` do llama.cpp); sem sufixo, `DEFAULT_QUANTS` decide. O modal lista as quantizações direto da API do Hugging Face e aceita o link do arquivo colado. vLLM recusa o sufixo.
- **GGUF dividido é um modelo só** (`gguf_sets` em `agent/executor_llama.py`, `ggufModels` no `web/wizard.js`, as duas com a mesma regra). Todas as partes (`-00001-of-0000N`) são baixadas na mesma pasta, porque o `hf_hub_download` com `local_dir` mantém as pastas do repositório, e o `--model` recebe a parte 1: o llama-server acha as outras sozinho. O modal mostra o tamanho somado, e split com parte faltando não é oferecido. Antes as partes eram descartadas, e o `unsloth/Qwen4-35B-A3B-GGUF`, que tem **todo** modelo dividido (até o Q4 de 33 GB), só oferecia as cabeças **MTP** (`MTP/mtp-*.gguf`, 1,5 GB, a predição de múltiplos tokens). Num Mac o deploy pegou uma delas e morreu com `unknown model architecture`. MTP e `mmproj` nunca são modelo: basta a pasta `MTP/` ou o nome `mtp-`. No Docker o mount é a pasta comum ao modelo e ao `mmproj` (modelo em subpasta, `mmproj` na raiz). O "Auto" do modal usa a regra do agent (substring de `DEFAULT_QUANTS` no nome, em ordem do repositório), então `UD-Q4_K_M` conta como Q4_K_M, e o nome mostrado é o que vai ser baixado.
- **O pin do llama.cpp (`BIN_VERSION`) decide quais arquiteturas sobem.** `b12977` é o build da v1.1.1, a primeira que carrega o Qwen4 (`qwen4exp`); a `b10327` não carregava. Ao subir o pin, confira os assets (`llama-<tag>-bin-<plataforma>`, com `digest` sha256 na API), rode o binário novo e regenere `tests/flags_llama.txt` com o `--help` dele. `unknown model architecture` no log vira a frase "llama.cpp older than this model". As imagens Docker do llama.cpp (`:server`, `:server-cuda`) **não** são pinadas e não são atualizadas depois do primeiro pull, e o CUDA nativo vem do fork PrismML (`prism-b9570`): nesses caminhos um modelo novo pode continuar recusado.
- `llama-bin/`, `llama-models/`, `sursumai.db*` e `sursumai-logs/` são ignorados pelo git.

### Tuning (os ajustes opcionais do deploy)

Campos do `Spec` que, vazios, deixam o runtime decidir — é assim que quase todo
deploy roda. `name` (só apresentação), `kv_cache`, `parallel`, `top_p`,
`repeat_penalty`; llama.cpp: `gpu_layers`, `threads`, `flash_attn`; vLLM:
`quantization`, `trust_remote_code`, `max_num_seqs`, `cpu_offload_gb`.

- **Validado no `Spec`**, não na máquina: valor errado vira frase no modal, não
  container que morre em um segundo com uma linha de C++.
- `kv_cache` usa as palavras do llama.cpp (`q8_0`) e `agent/executor.py`
  traduz para o que o vLLM chama (`--kv-cache-dtype fp8`). A interface mostra
  uma lista só; a grafia de cada runtime não vaza para o usuário.
- `top_p`/`repeat_penalty` são **só llama.cpp**: no vLLM são valores de
  requisição, não flags do servidor.
- **0 nos campos numéricos significa "de volta ao automático"** (`_AUTO_AT_ZERO`
  em `central/app.py`): sem isso um redeploy conseguia aumentar um valor mas
  nunca limpar, porque `None` quer dizer "mantém o que tinha".
- Na interface, trocar de runtime **esconde** os campos do outro, nunca apaga o
  que foi digitado, e só o botão *Reset to automatic* limpa. Campo que se perde
  num clique que você desfaz é o que faz o usuário brigar com o formulário.
- **Quantização no vLLM não é escolha, é leitura.** Quem quantiza é quem publicou
  o modelo, e o vLLM lê isso do repositório. O modal mostra o que a API do
  Hugging Face diz (`config.quantization_config.quant_method`) e não manda
  `--quantization`; oferecer AWQ para um repo de pesos completos só produzia
  container morto com "Cannot find the config file for awq". O campo do `Spec`
  continua existindo para quem usa a API direto.
- **`tests/flags_vllm.txt` e `tests/flags_llama.txt`** são o `--help` das imagens
  pinadas, e um teste garante que nenhuma flag nossa está fora dessas listas.
  Nasceu de um deploy morto numa GPU real: `--swap-space` existia na 0.9 e sumiu
  na 0.21 do vLLM, e o container respondia "unrecognized arguments". Ao mover um
  pin de imagem, regenere as listas. O equivalente do swap hoje é
  `--cpu-offload-gb`. No llama.cpp o flash attention já é `auto`, então KV cache
  quantizado não exige ligar nada.
- **Faster replies (MTP) é escolha do usuário, nunca padrão** (`Spec.mtp`,
  `agent/mtp.py`). A camada de multi-token prediction que alguns modelos trazem
  (Qwen3.5/3.6/4, DeepSeek, GLM) adivinha os próximos tokens e o servidor
  confere num passo só: mesma resposta, menos passos. O Unsloth mediu **1,51x**
  no Qwen4 35B-A3B (uma B200, uma conversa); com muitas conversas ao mesmo tempo
  o ganho cai. vLLM recebe `--speculative-config {"method":"mtp",
  "num_speculative_tokens":2}` (`mtp` é o nome que a 0.21 mantém; os nomes por
  modelo viraram apelido depreciado); llama.cpp recebe `--spec-type draft-mtp
  --spec-draft-n-max 2`, usando a camada que vem **dentro** do GGUF, sem baixar o
  `MTP/mtp-*.gguf` separado. Ligado onde não funciona, o servidor morre — por
  isso cada caso é recusado com frase **antes** de subir: no vLLM, o
  `config.json` sem `num_nextn_predict_layers`/`mtp_num_hidden_layers` (também
  dentro de `text_config`, onde o modelo de visão guarda o de linguagem;
  `qwen3_next` tem a camada sem a contagem); no llama.cpp, o GGUF sem
  `<arch>.nextn_predict_layers` (lido dos primeiros 8 MB por HTTP no preflight
  e, se não deu para saber, do arquivo baixado antes de subir), o build CUDA
  sem Docker (o fork PrismML b9570 é anterior ao `draft-mtp`) e a imagem
  `:server-cuda` antiga — ela não é pinada nem atualizada, e **não existe imagem
  na b12977**, então o agent pergunta ao `--help` da imagem que está na máquina.
- **Start recusado aparece em segundos, não em 15 minutos.** O `_deploy_job` do
  agent engolia o `TransportError` do start (download falho, recusa), e o
  central via o log parar de mexer e esperava o `STALL_TIMEOUT` inteiro para
  dizer "did not start in time". Agora o motivo fica em `START_ERRORS`, sai no
  status como `start_error`, o `_wait_healthy` desiste na hora e o
  `_why_it_died` mostra essa frase **antes** dos padrões do log — o log guarda
  também as subidas anteriores. Agent antigo não manda o campo e cai no caminho
  de antes.

### Endereçamento OpenAI

Uma URL só (`http://localhost:8001/v1`) e o `model` decide quem responde. `_resolve_target()` resolve nesta ordem, para nunca ficar ambíguo: `router`/`auto` → pool padrão; id exato de deploy; id ou nome de pool; nome do modelo (`Qwen/Qwen3-0.6B-GGUF`). Modelo desconhecido devolve 404 listando o que existe; modelo não pronto devolve 422 com o status. `/v1/models` lista deployments, pools e `router`.

### Router (pools)

`central/router.py`: um pool junta 2+ deploys e responde em `POST /v1/chat/completions` com `model="router"`. Modos: `escalation` (juiz LLM escala para o forte; latch após 2 escalações), `classifier` (juiz escolhe 1 entre N), `advisor` (juiz roda em background, vale no próximo turno), `stage` (regras por keyword, sem LLM), `round_robin`. Estado por conversa vem do `session_id` do cliente, expira em 1h, persistido em `router_sessions`; decisões em `router_log` (visíveis no modal do pool).

Todo outcome sai por `_served()` e carrega `served_model` — o campo `model` da resposta vira `"<pool> → <modelo> (<decisão>)"`, que é o que a UI mostra na tag da mensagem.

`pick_target()` decide **sem gerar** nos modos que conseguem (stage, round_robin, classifier, sessão latched); nesses casos o central faz streaming direto do deploy escolhido e só reescreve o campo `model` de cada chunk. `escalation`/`advisor` precisam ler uma primeira resposta antes de rotear, então a resposta já está pronta e é reenviada em fatias por `_replay_chunks` — fatias, nunca prefixos crescentes (esse era o bug: `text[:i+80]` fazia o cliente renderizar a resposta repetida).

### Portas de deploy

`core/ports.py` é a autoridade. O **central aloca** (menor porta livre em
9000-9099, sob `_port_lock`, com `UNIQUE INDEX` parcial em `deploys.port` como
palavra final) e grava em `spec.port`; o agent só usa o que recebe. O preflight
do agent checa se a porta está realmente livre na máquina.

`ports.legacy_port()` (o antigo `sha256(deploy_id) % 100`) existe **só** para
deploys criados antes da alocação continuarem respondendo onde estão ouvindo —
era exatamente o bug: 100 slots por hash colidem em ~50% já no 12º deploy, e
ninguém checava. Deploy legado (`port NULL`) ganha porta de verdade no próximo
redeploy. Nunca voltar a derivar porta de hash para deploy novo.

### Pools de N modelos

`_ladder()` é a ordem do pool (`pool_models`, filtrada por quem tem endpoint):
primeiro = mais barato, último = mais forte. `escalation`, `advisor` e `stage`
usam as duas pontas; `round_robin` percorre todos; `classifier` escolhe entre
todos. `weak_id`/`strong_id` na tabela `pools` são legado — leia pela ladder,
não por eles.

### Métricas

Retenção: `save_metrics` poda para os últimos `Store.METRICS_KEEP` snapshots por deploy (~3h a 10s) e há índice em `(deploy_id, ts DESC)` — sem isso a tabela crescia para sempre e cada poll do dashboard ficava mais lento.

`core/metrics.py` faz scrape dual do endpoint Prometheus: regex `vllm:{name}{labels}` e `llamacpp:{name}` (sem labels); `derive()` gera as rates. O agent passa `--metrics` ao llama (docker e binário). llama.cpp não expõe requests/failed/KV/TTFT/latency — a UI mostra "—" nesses campos.

### Auth e segredos

Email + senha com PBKDF2 (`central/auth.py`), sessões com token bearer via `HTTPBearer` (header `Authorization`, **não** `X-Auth`). `user_id` é o ponto em comum de todos os dados (deploys, pools, métricas). O token é guardado **hasheado** (`sessions.token_hash`, sha256) — a migração dropa a tabela antiga e todo mundo loga de novo uma vez.

Quatro segredos, quatro donos:

- **API key da conta** (`api_keys`, prefixo `sk-sursum-`) é o que o usuário usa: uma ou várias, nomeadas, revogáveis, guardadas com sha256 e mostradas em texto puro uma única vez. Vale para todos os modelos e pools da conta — chave por deployment estava errado, ninguém tem uma chave por modelo na OpenAI ou na Anthropic. **Escopo é só `/v1`**: `_api_user` aceita chave ou sessão; `_current_user` (gerenciamento) recusa chave com 403, para que uma chave vazada de um script não consiga destruir deployment nem criar outra chave.

- **`AGENT_KEY`** (`core/keys.py`) protege o agent. Gerada aleatória no 1º run em `~/.sursumai/agent.key` (0600); `AGENT_KEY` no ambiente ganha. Comparação sempre por `hmac.compare_digest`. O agent recusa subir com a chave de dev fora de loopback, e a checagem é um **middleware** — como dependência ela rodava depois da validação do corpo, devolvendo 422 antes de 401.
- **`Spec.api_key`** (prefixo `sk-internal-`) é **interno**, nunca exposto: tranca a porta do modelo para que nada mais na máquina fale com ela. Gerada em `POST /deploys`. Toda chamada ao endpoint do deploy (playground, router, judge, health probe, métricas) manda esse bearer; os specs ficam em `~/.sursumai/specs/` (0600) para sobreviver a um restart do agent. **Nunca colocar a chave em argv** — `" ".join(cmd)` vai para o log do deploy, que o README manda o usuário abrir quando algo falha, e argv é legível em `/proc/<PID>/cmdline`. llama-server lê de `--api-key-file` (arquivo 0600 em `~/.sursumai/deploys/`, montado read-only no container); vLLM não tem essa opção e recebe por `-e VLLM_API_KEY` (flag `-e` sem valor: o docker herda do processo chamador). O `-e`/`-v` tem que vir **antes** da imagem — depois dela tudo é argumento do servidor do modelo.
- **`auth_enforced`** no status do agent: depois de saudável, o agent faz uma sonda *sem* a chave e confirma que leva 401/403. Se um runtime ignorasse a chave, ele subiria aberto e a sonda autenticada passaria igual — controle de segurança que falha em silêncio é pior que nenhum. O central loga `error` se isso acontecer.
- **Token de sessão** protege a API do central, como acima.

### Portas dos três serviços

3000 / 8001 / 8010 por padrão, e **escolha de quem hospeda** por
`SURSUMAI_WEB_PORT`, `SURSUMAI_CENTRAL_PORT` e `SURSUMAI_AGENT_PORT`. Lidas e
validadas num lugar só (`core/ports.py`): fora de 1-65535, dentro de 9000-9099
(onde os modelos escutam) ou duas iguais param o processo com uma frase. O CLI,
o `start.sh` e o `web/server.py` leem de lá. A página não pode adivinhar a porta
do central — ela fala pelo proxy —, então pergunta em `GET /meta/config` e usa
isso no `publicBaseUrl()`; o padrão 8001 continua certo para quem não mexeu.

### Bind

Os 3 processos **e as portas dos deploys (9000-9099)** escutam em `127.0.0.1`. Exposição na rede é opt-in por `SURSUMAI_BIND` (respeitado por `start.sh`, `web/server.py`, o CLI e `ports.bind_host()`, que os executores usam no `--host` do llama e no `-p` do docker). Nunca voltar `0.0.0.0` como default: a porta do modelo publicada em `0.0.0.0` deixava o modelo na internet de qualquer VM com IP público, com a chave do deploy como única barreira — e em alguns hosts o bind em `0.0.0.0` é recusado e o servidor nem sobe.

## Peculiaridades

- SQLite com `check_same_thread=False` + WAL — necessário porque o central usa threads para o `agent_client`.
- Migrações em `central/db.py` são `CREATE TABLE IF NOT EXISTS` + `ALTER TABLE`; adicionar coluna nova segue esse padrão (não recriar tabela). Exceção deliberada: `sessions` foi recriada porque token em texto puro não migra.
- Ciclo de vida das apps é `lifespan` (não `@app.on_event`, depreciado na versão pinada do FastAPI); o `lifespan` do central cancela os loops de background ao encerrar.
- **Não engolir exceção.** `except Exception: pass` some com bug real (o `_metrics_loop` fazia isso e falha de scrape ficava idêntica a modelo ocioso). Use `log.debug` para o esperado e `log.exception` para o resto.
- **"Não pense" é o argumento MAIS as palavras.** Quem manda
  `chat_template_kwargs:{enable_thinking:false}` (ou `thinking:false`, ou
  `reasoning_effort` `none`/`minimal`) recebe também um `/no_think` na última
  mensagem do usuário — `_wants_no_thinking` + `_add_no_think` em
  `central/app.py`. Medido num 27B por llama.cpp, mesmo prompt: sem nada 5280
  chars de raciocínio em 67 s; só o argumento 8216 chars em 99 s (o runtime
  ignorou); com `/no_think` 677 chars em 10 s. O histórico não é reescrito e a
  conversa na tela continua sendo o que a pessoa digitou; em mensagem de visão
  o sufixo vai na parte de texto, nunca como parte nova. O "Fast" do Playground
  e do chat de pool manda o argumento — a tradução mora num lugar só.
- **Campo padrão da OpenAI que o central não repassa é campo que o usuário
  perde.** `PASSTHROUGH` em `central/app.py` (`response_format`, `stop`,
  `top_p`, `frequency_penalty`, `presence_penalty`, `seed`) vai para o modelo e
  **também para o pool** (`router._chat(..., extra)`), senão o mesmo pedido dá
  JSON num modelo e prosa num pool. `response_format` estava sendo descartado
  calado: quem pedia JSON schema recebia texto.
- **Desligar o raciocínio é no deploy, pela flag do template.** `Spec.thinking`
  (`""`, `off`, `low`, `medium`, `xhigh`) vira
  `--chat-template-kwargs {"enable_thinking": false}` ou
  `{"reasoning_effort": "<nível>"}` na subida do servidor, que é onde o prompt é
  montado. Medido num Qwen3.8 27B numa RTX 6000 Ada, extração de campos: 1175
  tokens e 26,1 s com raciocínio, **176 tokens e 4,5 s sem** — e `reasoning_content`
  vazio, sem `<think>` e sem divagação vazando no texto. A requisição ainda manda
  no que pedir: `chat_template_kwargs:{enable_thinking:true}` liga de volta num
  deploy desligado (`reasoning_effort` só vale com o pensamento ligado).
  **`/no_think` é o Qwen3 de 2025** e não existe no template do Qwen3.8 — por isso
  mandamos os dois.
- **Documento longo em lote: contexto é compartilhado entre as conversas.** 25 mil
  caracteres dão ~7 mil tokens; quatro ao mesmo tempo com `max_model_len` 16384
  devolvem "Context size has been exceeded". A conta é
  `max_model_len ≥ paralelos × tokens do maior documento`. Com 40960 e 4 slots:
  4,7 s um documento, **1,9 s por documento em lote de 4**.
- **`--reasoning-budget 0` não desliga o pensamento** — ele fecha a etiqueta e o
  raciocínio **vaza para a resposta** (medido num Qwen3 1.7B: 805 tokens de
  divagação em inglês dentro do `content`, contra 342 tokens de resposta limpa
  com o caminho do template). Não oferecer isso como opção. O que funciona é o
  `enable_thinking:false` + `/no_think` que o central já traduz.
- **API 100% default**: não mexer no thinking do modelo — sem `enable_thinking:false`. Reasoning conta em `completion_tokens` (verificado empiricamente). Um modelo pode gastar todo o contexto em reasoning (`content` vazio, `finish:length`) — aceito.
- **Erro de `/v1` é `error.message`; erro de gerenciamento é `detail`.** Um
  cliente OpenAI lê `error.message`, e o FastAPI escreve `{"detail": …}` — então
  toda recusa que este projeto escreveu com cuidado ("model not ready:
  provisioning", "no pool named X") chegava ao SDK como exceção de mensagem
  **vazia**, e quem chamava tinha que imprimir o corpo cru para saber algo. Os
  handlers em `central/app.py` reescrevem o formato **só sob `/v1`**: o
  `web/app.js` lê `data.detail` em toda chamada de gerenciamento, e reescrever
  tudo apagaria toda mensagem de erro do dashboard. Registrado na
  `StarletteHTTPException`, não na do FastAPI, para pegar também o 404/405 que o
  roteador levanta antes de qualquer handler. O 401 de `/v1` ainda não manda
  `WWW-Authenticate` (o `_api_user` levanta a própria exceção em vez de deixar o
  `HTTPBearer` fazer); o handler repassa o header quando existe.
- **Nível de log e teto do log de deploy em `core/logs.py`.** Nada no projeto
  chamava `logging.basicConfig`, o que tornava todo `log.debug` do código
  inalcançável — não havia como perguntar a uma máquina o que ela estava
  fazendo. `SURSUMAI_LOG` (padrão `info`) é esse jeito, e `setup()` é idempotente
  porque `uvicorn --reload` importa o app duas vezes e dois handlers na raiz
  imprimem tudo em dobro. O `metrics` tem poda e índice; `sursumai-logs/<id>.log`
  não tinha nada, e runtime falante escrevendo por semanas enche o disco da
  máquina que ele serve. `trim()` corta **no lugar** (nunca renomeia: o runtime
  mantém o fd aberto em modo append, que escreve no fim do *inode*, então um
  rename deixaria o processo escrevendo num arquivo que ninguém lê), guarda a
  metade mais nova, nunca começa no meio de uma linha, e é chamado no
  `_log_size()` do agent — o poll de 10 s do central, que já fazia `stat` nesse
  arquivo. O corte faz `log_bytes` **cair**, e o central observa `(stage,
  log_bytes)` procurando *mudança*, não crescimento, então log cortado nunca
  parece deploy travado. Teto por `SURSUMAI_LOG_MAX_MB` (64).
- **O proxy do web responde erro em JSON, e fecha a conexão ao recusar.** O 502
  era a string crua `backend unreachable: …` sob `Content-Type:
  application/json`; o `app.js` faz `res.json()`, que estoura, e o catch
  trocava o motivo que o proxy já sabia por um "could not connect" genérico.
  `_json_error` manda `detail` **e** `error`, para os dois leitores. Timeout do
  `urlopen` é `TimeoutError`, que não é `HTTPError` nem `URLError` e escapava de
  todos os `except` (traceback, socket derrubado, nenhum status) — agora é 504,
  e um `OSError` solto é 502. `Content-Length` malformado é 400 e corpo acima de
  `SURSUMAI_MAX_BODY_MB` (32) é 413, **recusado pela declaração, sem ler os
  bytes** — em loopback não é nada, mas `SURSUMAI_BIND` põe essa porta na rede.
  Recusa sem drenar o corpo **tem que fechar a conexão**: os bytes não lidos
  ficam no socket e o keep-alive os lê como requisição nova, então o cliente
  recebia nosso 413 seguido de um 400 falso.
- **O serviço é um comando, não parte do instalador.** Nada mantinha o SursumAI
  de pé: reboot derrubava, crash derrubava, e o `sursumai update` para os três
  processos e termina mandando você subir de novo — então a API ficava fora do
  update até alguém notar. `sursumai service install` resolve, com **launchd no
  macOS e systemd de usuário no Linux**, nos dois casos no nível do usuário (sem
  sudo, nada fora do `$HOME`). Fora do `install.sh` de propósito: o instalador é
  o único arquivo aqui que quebra instalação de todo mundo, launchd e systemd não
  se testam da mesma máquina, e serviço é decisão sobre o host. **Três units, uma
  por processo** — supervisor supervisiona um processo, e uma unit que sobe três e
  sai te dá "sobrevive a reboot" mas nunca percebe crash. `_service_commands()` é
  a fonte única de como os três sobem, lida pelo CLI e pelo serviço: arquivo de
  serviço que divergiu do CLI funciona até o dia em que ele é o único a subir as
  coisas. A configuração é gravada na unit (é o ponto: `SURSUMAI_BIND` como
  `export` numa shell é como uma instalação exposta volta calada para loopback
  depois do reboot), mas **segredo nunca** — qualquer variável com `KEY`, `TOKEN`,
  `SECRET` ou `PASSWORD` no nome é descartada, e o `AGENT_KEY` continua só no
  `~/.sursumai/agent.key`. No Linux, sem `loginctl enable-linger` a unit de
  usuário morre no logout, e o comando avisa.
- **Com serviço instalado, os outros comandos passam pelo gerenciador.** Achado
  no Mac logo depois do primeiro `service install`: o `KeepAlive` do launchd
  ressuscita o que morre, então `stop` (um `pkill`) não parava nada, `restart`
  subia cópias ao lado das ressuscitadas, e `update` fazia o launchd religar o
  código **antigo** enquanto o instalador copiava o novo. `_service_installed()`
  decide pelos arquivos de serviço; `_service_ctl()` faz `bootout`/`bootstrap`/
  `kickstart -k` (launchd, com `bootstrap` de plano B para job descarregado) ou
  `systemctl --user stop|start|restart`. O `update` com serviço **não para nada
  antes**: roda o instalador com `SURSUMAI_NO_START=1` e reinicia pelo
  gerenciador no fim — se o install falha, nunca saiu do ar. `service install`
  mata antes as cópias que o CLI subiu (senão as do serviço não pegam a porta e
  entram em loop), e `sursumai uninstall` remove o serviço (senão os plists
  apontam para uma instalação apagada, retentada a cada login). O `update` lê o
  `VERSION` instalado em vez de confiar no código de saída do instalador.
- **`bootout` volta antes de o launchd terminar.** No Mac, `sursumai stop` e
  logo depois `sursumai` deixaram o central e o agent fora: enquanto o job
  antigo está sendo desmontado, o launchd ainda responde por ele no `launchctl
  print` e recusa o `bootstrap` ("Bootstrap failed: 5: Input/output error"), e
  a recusa era ignorada. Por isso o `stop` só volta quando os jobs sumiram do
  `print` **e** as portas estão livres (`_launchd_wait_gone`), e o `service
  install` espera o job antigo sumir antes de carregar o novo. Como "carregado"
  e "sendo desmontado" são iguais no `print`, só a porta diz que um serviço não
  está lá: durante a espera de 90 s o `_start_processes` faz `bootstrap` de
  novo, a cada 5 s, no que ainda não subiu. Um job que o launchd recusa de vez
  vira aviso com o motivo dele, em vez de um "didn't come up" seco. O teste
  (`host` em `tests/test_cli_service.py`) modela o desmonte com ticks de relógio.
- **A última linha do `install.sh` é um `if`, seguido de `exit 0`.** Era
  `[ -d ~/.local/share/applications ] && echo …`: essa pasta é do menu do Linux
  e não existe no Mac, o teste dava falso e, sendo o último comando, todo
  install em macOS terminava com código 1 depois de "Installation complete".
  Nunca termine script com `cond && cmd`. O vigia do `run_with_timeout` é
  recolhido com `wait` depois do `kill`: o bash 3.2 do macOS anunciava
  `Terminated: 15` no meio de um install que ia bem.
- **Redeploy de modelo que está rodando.** Num Mac real o redeploy de um modelo
  saudável era recusado por "port 9000 is already in use — something outside
  SursumAI": quem estava na porta era o próprio modelo. Três defeitos: o
  preflight checava a porta antes de qualquer coisa parar o servidor antigo (só
  funcionava com modelo já morto); o start subia um `llama-server` novo **sem
  parar o antigo** e sobrescrevia o pid file, deixando um órfão na porta; e o
  pid file era o único jeito de achar o servidor, então o órfão fazia o deploy
  ler `failed` respondendo requisições. Agora o central manda `deploy_id` no
  preflight (**por keyword** — todo `agent_client` recebe o `agent` por último,
  e o Pro roteia por essa posição), o `_port_check` aceita a porta ocupada **só**
  pelo servidor do próprio deploy, o agent para o antigo (os dois executores,
  porque o runtime pode ter mudado) **depois** do preflight — config inválida
  nunca derruba o modelo que funcionava — e **antes de responder ao `POST
  /deploys`**, nunca no job em segundo plano: na 1.0.32 a parada ia no job, o
  primeiro poll do central achava o servidor **velho** saudável e dava o
  redeploy por concluído, e o reconcile pegava o intervalo antes do novo subir
  e marcava `failed` — com o novo saudável logo depois (visto no Mac). E
  `_binary_find` acha o `llama-server` pela linha de comando: o caminho do
  `--api-key-file` tem o id inteiro do deploy, então casa com ele e com nada
  mais. `is_running` adota o órfão (reescreve o pid file) e `stop` o mata. `ps -A
  -ww -o pid= -o args=`, nunca `-e` (no macOS `-e` imprime o ambiente).
- **Histórico do deploy em `deploy_events`.** O deploy tinha **uma** coluna
  `error`, sobrescrita em cada transição, então "por que isso virou `failed` às
  3h e voltou às 3h02" não tinha resposta em lugar nenhum — o router já guardava
  cada decisão em `router_log` enquanto o deploy, que é o objeto mais importante,
  não guardava nada. Log não resolve: é saída do runtime, vive na máquina e agora
  é cortado. Gravado no `Store.update()`, que é por onde toda transição passa, e
  **só quando `(status, error)` mudou** — o reconcile chama `update` sem mudar
  nada, e uma linha por passada enterraria as transições reais. Começa no
  nascimento, para a primeira linha responder "quando isso foi pedido". Poda por
  `EVENTS_KEEP` (200) pela mesma razão do `METRICS_KEEP`, e índice em
  `(deploy_id, created_at DESC)`. Exposto em `GET /deploys/{id}/events`, com
  sessão e dono — API key recebe 403, igual ao resto do gerenciamento.
- **Teto por credencial no `/v1`, que acompanha a exposição.** A chave da conta
  era a única coisa na frente dos modelos e nada contava quantas vezes era usada,
  então chave vazada em script, histórico de git ou log de chat era inferência de
  graça para quem achasse. O limite **não** tem número fixo para todo mundo:
  desligado em loopback, `SURSUMAI_RATE_LIMIT` ou 120/min quando o
  `SURSUMAI_BIND` abre a porta. Ligar para toda instalação quebraria o que este
  arquivo documenta como normal — quatro documentos em paralelo, um bench — por
  um risco que instalação em loopback não tem. Checado no `_api_user`, **depois**
  de a credencial ser válida (senão qualquer um gasta o limite de outro chutando
  chaves) e lá em vez de rota por rota porque todo `/v1` depende dele. O balde é
  indexado pelo mesmo digest que o banco guarda, nunca pela chave em texto. Em
  memória de propósito: o central é um processo, e uma linha por requisição seria
  problema pior que o resolvido. Janela deslizante, não minuto fixo — bucket fixo
  deixa passar o dobro na virada.
- **CORS sai do `core/ports.py` e segue o bind.** Era o par `localhost:3000`
  escrito à mão, que não servia ninguém depois que o `SURSUMAI_BIND` move o
  dashboard para um endereço de rede — e o front do cliente não tinha entrada
  nenhuma. O dashboard nunca precisou disso: todo `fetch` dele vai para `/api` na
  própria origem, pelo proxy, e o `publicBaseUrl()` só é exibido como texto.
  `SURSUMAI_CORS_ORIGINS` aceita lista separada por vírgula ou `*`; o `*` não é o
  buraco que parece **aqui** porque esta API autentica por bearer e nunca por
  cookie, então página hostil não consegue ler a chave do localStorage de outra
  origem. Seria buraco se a autenticação fosse por cookie.
- **Imagem é dimensionada no central, pelas regras do `detail` da OpenAI**
  (`central/images.py`). Nada dimensionava: foto de celular de 12 MP ia crua
  para o runtime, e modelo de visão transforma pixel em token na mesma memória
  onde vivem os pesos e o KV cache — num MacBook (memória unificada) é assim que
  o `llama-server` morre e o deploy amanhece `failed`. A OpenAI e a Anthropic
  nunca deixam imagem crua chegar no modelo; o llama.cpp deixa. Não pode ser
  flag do runtime: `--image-max-tokens` vale para o servidor inteiro, e o
  `detail` é por requisição. Esquema de patches de 32 px: `low` cabe em 512×512;
  `high` borda ≤ 2048 **e** ≤ 2.500 patches (busca binária, para não encolher
  mais que o necessário); `original` sem redimensionar e recusado acima de
  30.000 patches. **Duas divergências deliberadas da OpenAI:** `auto` (o padrão)
  é `high`, não `original` — resolução cheia por padrão é exatamente o caso que
  derruba um notebook; e acima de `MAX_PIXELS` (89,5 MP, o limite de bomba do
  próprio Pillow, escrito por extenso para não mudar com upgrade) a imagem é
  **recusada pelo cabeçalho, sem decodificar**, onde a OpenAI redimensionaria —
  um PNG de 1 MB pode declarar um tamanho que decodifica em gigabytes. Imagem
  que já cabe passa **byte a byte**, sem recompressão. WEBP é sempre
  reconvertido para PNG: o llama.cpp decodifica com `stb_image`, que **não lê
  WEBP**, então WEBP intacto morria no runtime. A rotação EXIF é aplicada nos
  pixels ao reconverter (senão a foto em retrato chega deitada). JPEG grande é
  decodificado já reduzido (`draft`). No máximo 2 imagens processadas ao mesmo
  tempo (semáforo de thread; o trabalho roda em `asyncio.to_thread`). URL
  `http(s)` **não** é baixada: o central buscaria qualquer endereço que o
  chamador nomeasse, de dentro da rede dele. Erro é 400 no formato de cada
  leitor; Pillow ausente é 503 com frase, e chat de texto continua igual.
  Chat só de texto nem entra nesse caminho (`has_inline_images`).
- **Pillow é pinado em 12.3.0, não 13.** O 13.0 não publica wheel para Python
  3.10, que este projeto suporta — o `pip` tentaria compilar e o install
  quebraria. Ao subir o pin, confira as wheels de cp310 a cp313 em macOS (arm e
  x86) e Linux (x86 e arm).
- **Teto de corpo no central, não só no proxy.** `core/limits.py` (`MAX_BODY`,
  `SURSUMAI_MAX_BODY_MB`, 32 MB — o mesmo número da Anthropic) é lido pelos
  dois. O uvicorn lê o corpo inteiro para a memória antes de qualquer rota, e o
  central é o processo dono do banco e de toda decisão: com `SURSUMAI_BIND`, 2 GB
  na porta 8001 derrubavam o plano de controle. `central/bodylimit.py` é ASGI
  puro (dependência roda depois de o corpo ser lido). Corpo declarado acima do
  teto é recusado **pela declaração, sem ler um byte**. Chunked é lido **pelo
  middleware**, contando, e entregue ao app só se couber — levantar exceção de
  dentro do `receive` não funciona, porque o FastAPI transforma qualquer erro
  lendo o corpo num 400 "error parsing the body". Registrado **antes** do CORS
  (o último `add_middleware` é o mais externo), para o 413 sair com cabeçalho de
  CORS e o navegador de outra origem ver o motivo, não um "erro de CORS".
- **Arquivos do dashboard vão com `Cache-Control: no-cache`.** Sem cabeçalho, o
  navegador aplica frescor heurístico e reusa a cópia sem perguntar — e o
  `sursumai update` para o web, então uma cópia cortada no meio, ou de outra
  versão ao lado de um `index.html` novo, aparecia como página meio estilizada
  sem pista nenhuma (visto no Mac: os cards de resumo virando texto corrido).
  `no-cache` não é "não guarde": o navegador pergunta antes, e o
  `SimpleHTTPRequestHandler` já responde 304 pelo `Last-Modified`. Escolhido no
  lugar de `?v=` na URL, que exigiria lembrar de trocar o número a cada release.
  O `/api` fica de fora porque o `_forward` já manda o próprio `no-cache` (senão
  o cabeçalho sairia duas vezes), e o `end_headers` usa `getattr(self, "path")`
  porque o `send_error` de linha de requisição malformada roda antes de o
  `self.path` existir.
- **Intervalo em teste se mede com `time.monotonic()`.** O relógio do WSL deriva
  e é ressincronizado com o Windows, e um teste de streaming viu o último token
  chegar 15 s *antes* do primeiro e falhou como "bufferizado".
- **Timeout de chat é `SURSUMAI_CHAT_TIMEOUT` (900 s)**, não 180: modelo que raciocina num notebook pensa por minutos, e o timeout antigo cortava e dizia "unreachable" com o modelo vivo. Timeout diz que o modelo está demorando; só conexão recusada diz unreachable. O juiz do router tem `JUDGE_MAX_TOKENS = 1024` pelo mesmo motivo — com 120 um juiz que pensa devolvia veredito vazio e o router nunca escalava. Preflight de porta espera até `SURSUMAI_PORT_WAIT` (90 s) por uma porta recém-liberada (o Docker Desktop leva 30 s+).
- **URL que o usuário copia é sempre absoluta e sempre `/v1`.** `API` (`"/api"`) é relativo e só funciona dentro da página, pelo proxy do web; snippets, Base URL e o curl do Playground usam `publicBaseUrl()` (`http://<host>:8001/v1`). Um snippet com `base_url="/api/v1"` quebrou no primeiro `python`, e o curl de modelo apontava para `/deploys/{id}/chat` — rota de gerenciamento que recusa API key com 403.
- Resposta direta de um deploy volta com `model` = `spec.model`: o llama-server devolve o caminho do GGUF no container (`/models/…gguf`). Vale para resposta normal e streaming (`_relabel_upstream` com `session_id=None`).
- **Espera tem nome.** `.orb` (CSS puro em `web/style.css`) substitui o spinner onde a espera é longa, com um estado por tipo: `checking`, `downloading`, `starting`, `thinking` (chat) e `judging` (pool). O estado do deploy sai de `deployOrbState()` pelo `stage` que o agent reporta — cuidado com "already downloaded", que contém a palavra e é o estado oposto. No chat o orb vive dentro do `.content` e some sozinho na primeira palavra, porque `textContent +=` troca o filho. Nada de biblioteca: a `thinking-orbs` é React + npm, e o dashboard não tem build nem internet garantida. Respeita `prefers-reduced-motion`.
- **Deploy é abandonado quando para de andar, não quando um relógio acaba.**
  `_wait_healthy` usa `STALL_TIMEOUT` (15 min sem mexer) com teto absoluto
  `MAX_PROVISION` (4 h); o sinal de vida é `(stage, log_bytes)` do status do
  agent. Baixar 4 GiB numa conexão doméstica levou 27 min e o timeout fixo de
  30 min reprovava o deploy com o log escrevendo progresso.
  **Quem não escreve nada é reprovado**: o download de GGUF (`hf_hub_download`)
  não escrevia no log do deploy, e a parte 1 de 22 GB do Qwen4 foi dada como
  "did not start in time" no meio do download, num Mac, com o download
  seguindo sem ninguém ver (a central não para o agent ao desistir). Agora
  `_download_progress` escreve `nome: 12.3 GB of 22.0 GB` a cada
  `SURSUMAI_PROGRESS_EVERY` (15 s), contando os bytes sob a pasta do modelo
  (independe de onde o `huggingface_hub` guarda o `.incomplete`; o tamanho vem
  do `files_metadata` do `model_info`), e quem espera o download de outro
  deploy escreve uma linha por minuto. O mesmo informe renova o `mtime` da trava
  `.downloading`, e é assim que quem espera distingue um download vivo de um
  que um restart do agent matou: trava sem toque há `_lock_stale_after()`
  (2 min) não é de ninguém. A regra antiga era 1 h, e um download vivo mais
  longo que isso tinha a trava tomada. Qualquer espera nova no agent precisa
  escrever no log. O download retomado conta o que já estava no `.cache` do
  hub, e o número nunca passa do tamanho do arquivo. Na prática o hub baixa
  por blocos (xet) e grava o parcial em saltos de ~64 MB, então o número fica
  em 0 nos primeiros segundos e um download interrompido quase não retoma nada.
- **Apagar um deploy durante o download não sobe servidor nenhum.** A thread do
  download não pode ser interrompida, e ao terminar o `start()` subia o
  `llama-server` de um deploy que não existia mais: porta e memória presas sem
  ninguém saber (Qwen4 de 33 GB, apagado no meio do download num Mac).
  `_STARTS` guarda qual `start()` é dono de cada deploy; o `stop()` tira, e um
  start que perdeu o deploy não lança nada. Como o redeploy para antes de
  subir, um start antigo ainda baixando cede a vez ao novo.
- **Runtime que morre explica o porquê.** `_DEATHS` + `_why_it_died()` em `central/app.py` leem o log do deploy e devolvem uma frase com o próximo passo ("this model was not published quantized that way — set Quantization back to None"). Cada padrão veio de uma falha real numa GPU; não adivinhe, acrescente quando vir outra. Case o texto do **erro**, não o nome da opção: `trust_remote_code` aparece no dump de configuração do vLLM mesmo quando está ligado, e a mensagem mandava ligar o que já estava. O traceback continua em Logs.
- **UI sem enchimento.** Card saudável não mostra o checklist do preflight (fica no Details); métrica que o runtime não exporta (llama: requests, TTFT, KV, latência, token/s) não vira quadrado com "—", some; o reasoning do modelo fica recolhido num `<details>`; a resposta é renderizada por `web/markdown.js` (abaixo). O card do pool mostra o estado real (verde só com todos os membros rodando, vermelho com menos de 2) e o modal de pool pré-seleciona do menor para o maior modelo (`paramsOf` pelo nome) — a ordem é a configuração do router.
- **Resposta do modelo: markdown e TeX, sem biblioteca** (`web/markdown.js`,
  carregado logo depois do `app.js`). O renderizador antigo era cinco regex no
  texto inteiro: `**Aidan N. Gomez\* †**` aparecia com os asteriscos na tela,
  `---` ficava como traços e fórmula era TeX cru. Agora lê blocos (código, `$$`
  e `\[ \]`, títulos, linha, citação, listas aninhadas, tabela, parágrafo com
  quebra de linha preservada) e depois as marcas de cada bloco. Tudo que o
  modelo escreveu é escapado; link só `http(s)`. A matemática sai de
  `texToHtml`, um leitor de TeX pequeno (frações, raízes, índices, grego,
  `\mathbb`, matrizes, espaçamento de relação e operador como o TeX faz);
  comando desconhecido aparece como texto, nunca some. KaTeX/MathJax ficaram de
  fora pelo mesmo motivo do orb: sem build e sem internet garantida. `$5 e $10`
  continua dinheiro. Testes em `tests/app_markdown.js` (node, pelo pytest).
- **Catálogo de modelos (`catalog/`, `sursumai.com/models`).** **Ninguém escolhe
  os modelos.** `catalog/build.py` lê o ranking do Hugging Face (texto e visão,
  por downloads e em alta) e entra todo modelo de chat usado o bastante
  (`catalog/rules.json`: piso de downloads, novo em alta com menos, orgs e palavras
  de teste fora) que **o deploy consegue rodar**: a arquitetura está no registro do
  vLLM e na lista do llama.cpp **das versões pinadas no agent** (`hub.runtimes()`
  lê `IMAGE` e `BIN_VERSION` e baixa o código-fonte daquela tag) e cabe numa das
  máquinas de `hardware.json`. Foi assim que se viu que o vLLM 0.21 não carrega o
  Qwen4 — o catálogo antigo, feito à mão, oferecia. **Um modelo é o repositório
  original**; GGUF feito dele é o caminho do llama.cpp, upload FP8/AWQ/GPTQ é um
  caminho menor do vLLM, cópia em outra conta (unsloth/Qwen3-8B) é o mesmo modelo,
  e os downloads de todos somam no dele — a relação vem das tags `base_model:` do
  Hub, e GGUF que não diz de onde veio casa pelo nome (`stem`). O GGUF escolhido é
  o primeiro de `gguf_publishers` que tem um que o deploy aceita. vLLM fica de fora
  quando o original é gated (o deploy não teria o token) ou a arquitetura não está
  na versão pinada, e a página diz qual dos dois; NVFP4 fica de fora (só Blackwell).
  Famílias saem do nome (`family_of`: sem tamanhos, datas, instruct/it).
  **Memória** (`catalog/memory.py`): arquivo + `mmproj` + KV do contexto + 0,8 GiB +
  3%, com o KV lido do cabeçalho do GGUF por HTTP Range ou, sem GGUF, do
  `config.json` (`from_config`: `text_config`, `layer_types`,
  `hybrid_override_pattern`, MLA; layout que não entende conta todas as camadas,
  errando para mais). Camada linear não guarda cache (Qwen4: 10 de 40), camada de
  janela guarda só a janela e pode ter cabeça menor (`key_length_swa`; o padrão do
  Gemma 4 é **array de bool**, que o leitor pulava), MLA guarda um latente.
  **Conselho** (`catalog/advice.py`): Mac usa 2/3 da memória até 36 GB e 3/4
  acima, NVIDIA 94%; o GGUF mais fiel que deixa 32K (6 e 8 bits só com folga);
  2 bits **só** para ≥ 100B; parte na CPU só para MoE em placa de desktop; vLLM só
  em NVIDIA, com 90% da placa, o original se deixa 32K e senão o upload menor;
  pesos contados **só na raiz** do repositório (o `openai/gpt-oss` tem cópia em
  `original/`). Os comandos levam `--runtime` quando o nome do repositório não diz,
  e o link `localhost:3000/#/new?model=…&ctx=…&rt=…&mtp=1` (`takeDeployLink` no
  `web/app.js`, `openWizardWith` no `wizard.js`) abre o formulário preenchido e
  **nunca** sobe nada. Velocidade não aparece: só número medido. **Atualiza
  sozinho todo dia** (`.github/workflows/catalog.yml`, 06:17 UTC): build, testes do
  catálogo e só então `wrangler pages deploy` do `site/` inteiro do `main` — o
  que está no `main` em `site/` vai ao ar no dia seguinte. O que cada repositório
  tinha fica em `catalog/cache.json` (fora do git, no cache do Actions) com o
  commit em que foi lido, então um dia só lê o que mudou; sem o cache é ~20 min.
  Proteções para rodar sem ninguém olhando: o Hub ritmado e o 429 esperado;
  modelo que falha no dia **mantém a entrada de ontem**; catálogo que encolhe mais
  de 20% não é escrito; o cache guarda o cabeçalho e o `config.json` **crus** e a
  conta é refeita a cada build, então corrigir a conta não baixa nada de novo — só
  mudar o leitor do GGUF invalida (`parser_version()`, hash das funções). O secret `CLOUDFLARE_API_TOKEN`
  (Pages: Edit) é o que publica. Rodar o catálogo achou um defeito do deploy:
  repositório com **modelo rascunho** de speculative decoding (`eagle3-*`,
  `dspark-*`, `dflash-*`) oferecia o rascunho como modelo, e o
  `gpt-oss-120b-MXFP4.gguf` não era reconhecido — `_DRAFTS` e o regex do
  `gguf_quant` (com o espelho no `wizard.js`) resolvem. `catalog/` não vai no
  tarball. **As páginas não ficam no git** — só o `site/models/models.json` (os
  testes e o "mantém o de ontem" leem dele); antes de um `wrangler pages deploy`
  à mão, rode `python -m catalog.pages`, senão o `/models` sai sem páginas. Mudou
  as regras de propósito e o catálogo encolheu mais de 20%? `--allow-shrink`.
  Finetune de terceiro precisa de 100 mil downloads (original, 20 mil); base,
  pré-treinado, NSFW e uncensored/abliterated ficam de fora. Testes em
  `tests/test_catalog.py`.
- **`skills/sursumai/SKILL.md` ensina um agente de código a operar o SursumAI**
  pelo CLI (deploy, `events`, `machine`, `pool`, `keys`, chat). `sursumai skill`
  copia para `~/.claude/skills/` e `~/.codex/skills/` (só onde o agente existe).
  O skill manda perguntar antes de deploy, destroy e update, e nunca pedir a
  senha: o login é o usuário que faz. `tests/test_cli_agent.py` garante que todo
  comando e flag citado no skill existe no CLI e que todo campo que o `deploy`
  manda é um que o `DeployRequest` lê — skill que ensina flag inexistente é o
  agente errando com confiança.
- O proxy de chat (`POST /deploys/{id}/chat`) aceita `messages: list[dict]` genérico, para o playground mandar `image_url` (data URL base64) em modelos de visão. O botão "Image" só habilita se o preflight trouxe `vision.ok`.
- `requirements.txt` é mínimo e **todo pinado com `==`** (fastapi, uvicorn, huggingface_hub, python-dotenv, pillow): instalador que resolve "latest" dá um build diferente para cada usuário. vLLM vem da imagem docker, nunca do pip.
- `VERSION` é lido por `/meta/update` e por `sursumai update`. O "latest" vem do **release mais novo** na API do GitHub, não de `raw/main/VERSION`; o update baixa o `install.sh` da própria tag e roda com `SURSUMAI_VERSION=v<X.Y.Z>`. Ao lançar: bump em `VERSION`, no `SURSUMAI_PINNED` do `install.sh`, no comando de instalação do README e do site (`site/index.html`, `site/site.js`), e publique o `SHA256SUMS` do tarball no release (o instalador aborta se o hash não bater, e só avisa se não houver hash publicado).

### Uma edição só

Free e Pro são **o mesmo build**: mesma pasta (`~/sursumai`), mesmo comando,
mesmo banco, **um repositório de atualização** (este). O que muda é uma conta:

- `core/account.py` — token (`sursum_pat_…`) + entitlement assinado com data.
  Offline por desenho: o último entitlement vale até expirar; arquivo corrompido
  = edição grátis, nunca app que não sobe. Ed25519 em Python puro
  (`core/ed25519.py`, vetores do RFC 8032) porque `requirements.txt` tem quatro
  pacotes de propósito.
- `core/promodule.py` — baixa, verifica e carrega o módulo; esquece o import
  antigo ao atualizar (senão uma atualização instalava e seguia rodando a versão
  velha) e pede reinício se o antigo já serve rotas.
- `central/app.py` — `ProHooks`/`pro_hooks`: `agent_url`, `reachable_endpoint`,
  `check_target`, `on_destroy`, `unreachable_reason`, `startup`, `shutdown`.
  Vazios aqui; o módulo preenche no `register()`.
- `web/app.js` — `proDeployFields`, `onProView`, `onDeployModalOpen`, `capsUrl`,
  `fitUrl`, `deployWhere`, `displayUrl`, `proReviewNote`: padrões que não fazem
  nada; o script do módulo sobrescreve. A página Machines é `#machinesRoot`, que
  o módulo preenche, e o passo Where do deploy tem `#whereSec`/`#whereCards`
  para os cards dele (escondido, os cards grátis do app aparecem). O HTML guarda
  ainda um `.dash-tabs` escondido e o `#keysView`: são onde um módulo da época
  das abas se encaixa, e sem eles ele quebra o dashboard até atualizar.
