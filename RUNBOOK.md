# Runbook

Procedimentos repetíveis para os projetos que usam este CI. Escrito a partir do
que foi executado em `sistema_trilhas`, `sistema_arq` e `site_stolben` — os
comandos abaixo são os que rodaram de verdade, não um esboço.

Substitua `PROJETO` pelo nome do repositório em cada bloco.

---

## 1. Adotar o CI num projeto

### 1.1 Criar o chamador

`.github/workflows/ci.yml` no projeto:

```yaml
name: CI

# O pipeline vive em github.com/rigst/ci. Ajuste lá vale para todos os projetos.

on:
  push:
    branches: [main]
  pull_request:

permissions:
  contents: read

jobs:
  ci:
    uses: rigst/ci/.github/workflows/python-django.yml@v1
    secrets: inherit
    with:
      django-settings-module: config.settings.production
      source-paths: "app1 app2 config"
      soft-fail: "mypy,pytest,bandit,pip-audit"
```

Comece com tudo em `soft-fail`. A primeira execução mostra o tamanho real do
passivo; retire da lista conforme cada etapa zerar. Ligar tudo de uma vez num
projeto existente produz um build vermelho que ninguém olha.

Para site estático, troque por `static-site.yml@v1`, que não recebe parâmetros.

### 1.2 Ajustar o que a primeira execução acusar

Os tropeços recorrentes, em ordem de frequência:

| Sintoma | Causa | Correção |
|---|---|---|
| `exit code 5` no pytest | nenhum teste coletado | `python_files = tests.py tests_*.py test_*.py` no `pytest.ini` |
| Erros de `SECURE_SSL_REDIRECT`, TLS ou `ALLOWED_HOSTS` nos testes | testes rodando nos settings de produção | `test-settings-module` e `test-env` |
| `check --deploy` falha em aviso deliberado | `--fail-level WARNING` | `django-check-fail-level: ERROR`, com o motivo em comentário |
| Conexão recusada em Redis/Celery | projeto espera serviço externo | esvazie as URLs no `test-env` e deixe o fallback do projeto agir |
| `files.E001` no `check` | `FILE_UPLOAD_TEMP_DIR` aponta para `media/tmp`, que não é versionado | torne a setting configurável por env e aponte para `/tmp` no CI |
| `ValueError: Unable to configure handler 'file'` | handler de log abre o arquivo ao importar os settings | `LOG_DIR=/tmp` no `django-env` |
| `PermissionError: /var/www/...` nos testes | `STATIC_ROOT`/`MEDIA_ROOT` apontam para o servidor | aponte para `/tmp/...` no `test-env` |
| `FileNotFoundError` de binário (`pdftoppm`, `gs`) | dependência de sistema | `apt-packages: "poppler-utils"` |

### 1.2.1 Depois do primeiro `ruff --fix`, confira os signals

Esta é a mais perigosa da lista, porque **não falha o build**:

```bash
grep -A3 "def ready" */apps.py | grep -B1 pass
```

O `ready()` do `AppConfig` importa o módulo de signals só pelo efeito colateral
de registrar os receivers. Para o ruff é import não usado, e o `--fix` troca a
linha por `pass`, desligando todos os signals do app em silêncio. O baseline
compartilhado já ignora `F401` em `**/apps.py`, mas projeto com config própria
precisa repetir a exceção. Aconteceu em `sistema_orcamentos`: o recálculo de
totais parou, e só um teste de domínio pegou.

### 1.2.2 Dependência desatualizada esconde CVE

**Faixa não atualiza nada sozinha.** Declarar `Django>=6.0,<7.0` só permite que
uma versão nova entre quando alguém roda `pip install -U`; o venv de produção
fica parado onde estava. `sistema_trilhas` e `sistema_questoes` declaravam faixa
e mesmo assim seguiam no 6.0.6 com três CVEs, enquanto os projetos de pin exato
já estavam corrigidos — foi essa suposição errada que criou o ponto cego. Pin
exato e faixa envelhecem igual; muda só o comando que corrige.

O `pip-audit` do pipeline audita o `requirements.txt`, **não o venv que está
rodando**. Os dois divergem. Para auditar produção de verdade:

```bash
/var/www/PROJETO/venv/bin/pip freeze > /tmp/prod.txt
pip-audit -r /tmp/prod.txt
```

**Ao corrigir CVE, prenda o minor.** `pip install -U -r requirements.txt` numa
faixa `<7.0` traz o minor seguinte (6.0.6 → **6.1**), que é mudança de
comportamento no meio de um hotfix de segurança. Peça a série explicitamente:

```bash
venv/bin/pip install -U -r requirements.txt "Django>=6.0,<6.1" cryptography
```

`cryptography` entra à mão porque é dependência transitiva: não está no
`requirements.txt`, e o `-U` não alcança o que não está listado.

Migração de minor é trabalho à parte, com a suíte rodada antes.

Nunca forje variável de ambiente só para calar uma checagem de segurança: isso
produz verde falso. Se o aviso é deliberado, suba o `fail-level` e registre por
quê.

### 1.3 Ligar a proteção de branch

Só depois que o gate `ci / CI` estiver verde ao menos uma vez — a proteção exige
um check que precisa existir.

```bash
cat > /tmp/prot.json <<'JSON'
{
  "required_status_checks": { "strict": true, "contexts": ["ci / CI"] },
  "enforce_admins": false,
  "required_pull_request_reviews": null,
  "restrictions": null,
  "allow_force_pushes": false,
  "allow_deletions": false,
  "required_conversation_resolution": true
}
JSON
gh api -X PUT repos/rigst/PROJETO/branches/main/protection --input /tmp/prot.json
```

Conferir:

```bash
gh api repos/rigst/PROJETO/branches/main/protection \
  --jq '.required_status_checks.contexts, .enforce_admins.enabled'
```

**O nome do check é `ci / CI`, não `CI`.** O prefixo é o nome do job no
chamador. Errar isso deixa o branch travado esperando um check que nunca chega.
Para descobrir o nome exato num repositório:

```bash
SHA=$(gh api repos/rigst/PROJETO/commits/main --jq '.sha')
gh api "repos/rigst/PROJETO/commits/$SHA/check-runs" --jq '.check_runs[].name'
```

No repositório `ci` o check chama-se `actionlint`.

**`enforce_admins: false` é deliberado**: o dono continua podendo dar push
direto em `main`, enquanto contribuição externa passa obrigatoriamente por PR
com CI verde. Para fechar também para o dono — o que obriga PR para tudo,
inclusive correção de uma linha — troque para `true`.

**Repositório privado não aceita proteção de branch** no plano gratuito: a API
responde `Upgrade to GitHub Pro or make this repository public`. Ou o
repositório abre, ou a proteção fica de fora — não há meio-termo.

**Não exija `SonarCloud Code Analysis`.** Esse check vem do app do SonarCloud e
reflete o Quality Gate, que fica vermelho enquanto houver dívida antiga.
Exigi-lo trava todo merge por motivo não relacionado à mudança.

**Enquanto o `soft-fail` não estiver vazio, exigir só `ci / CI` não bloqueia
nada nas etapas que ele tolera.** O agregador aplica a própria lógica de
soft-fail internamente e reporta sucesso mesmo com `ruff`/`mypy`/o-que-for
vermelho, contanto que estejam na lista. Se quiser que uma etapa específica
já trave o merge antes de zerar o `soft-fail` por completo, liste o contexto
dela também (`ci / mypy (tipos)`, por exemplo) em `required_status_checks` —
funciona independente do que o agregador decide, porque a branch protection
olha o status de cada check individualmente.

**Ao converter `requirements.txt` de faixa para pin exato (seção 5.1) com PRs
do Dependabot já abertos, todos eles ficam com merge conflitante** — o formato
que a branch de cada PR espera não existe mais na `main`. Não dá pra só
atualizar a branch (`pulls/{n}/update-branch`); feche os PRs afetados
(`gh pr close` — comentando o motivo é uma cortesia, não requisito) e deixe o
Dependabot reabrir a proposta equivalente no formato novo no próximo ciclo.

**Ligar `run-lock` pela primeira vez com PRs do Dependabot antigos já
abertos** (que preservavam suas próprias branches sem tocar em
`requirements.lock`) também gera conflito, mas de outro tipo: `CONFLICT
(add/add)` ao tentar mesclar a `main` — os dois lados criaram o arquivo de
forma independente. Aqui dá pra resolver sem fechar o PR: `git merge
origin/main` na branch, deixar o `requirements.lock` em conflito, rodar
`python scripts/gerar_lock.py` por cima pra sobrescrever com a versão
correta, `git add requirements.lock` e commitar o merge normalmente.

---

## 2. Codecov e SonarQube Cloud

### 2.1 Codecov

Token **por repositório**, em [codecov.io](https://codecov.io) → projeto →
*Settings* → *Repository Upload Token*.

```bash
gh secret set CODECOV_TOKEN --repo rigst/PROJETO
```

Sem `--body`: o `gh` pede o valor de forma oculta e o token não fica no
histórico do shell.

É obrigatório mesmo em repositório público — o upload sem autenticação não
existe mais no GitHub Actions.

### 2.2 SonarQube Cloud

Token **por conta**, o mesmo serve para todos os projetos. Avatar → *My Account*
→ *Security* → *Generate Tokens*.

```bash
gh secret set SONAR_TOKEN --repo rigst/PROJETO
```

No `ci.yml`:

```yaml
      run-sonar: true
      sonar-project-key: rigst_PROJETO
      sonar-organization: rigst
```

Em cada projeto no SonarCloud, desligue **Automatic Analysis** em
*Administration* → *Analysis Method*: ela e a análise por CI se excluem.

Só funciona em repositório público (limite do plano gratuito).

**O token é de conta, mas o secret é por repositório — e não dá pra copiar um
pro outro.** A API do GitHub nunca devolve o valor de um secret já salvo (nem
pra quem tem admin), só permite escrever. Mesmo reaproveitando o mesmo token
gerado no SonarCloud para vários projetos, é preciso gerar/colar o valor de
novo em cada `gh secret set --repo` — não existe atalho de "espelhar" um
secret existente.

**PR aberto pelo Dependabot não recebe os secrets do repositório** — é
restrição de segurança do próprio GitHub Actions, não bug de configuração.
Sem o `SONAR_TOKEN`, o job falha com "Not authorized" em toda atualização de
dependência, e como o `CI` costuma ser obrigatório na branch protection, isso
trava o Dependabot inteiro. Desligue o Sonar só nesses PRs, condicionando ao
autor do evento:

```yaml
      run-sonar: ${{ github.actor != 'dependabot[bot]' }}
```

### 2.3 Depois de renomear um branch

O SonarCloud guarda o nome do branch principal por projeto, definido na
importação, e **não acompanha o rename feito no GitHub**. O sintoma é cruel: o
job fica verde e nenhuma análise nova aparece.

```bash
# Se responder "not allowed to access data from non main branches", é isso.
curl -s "https://sonarcloud.io/api/measures/component?component=rigst_PROJETO&branch=main&metricKeys=ncloc"
```

Corrija em *Administration* → *Branches and Pull Requests* → renomear o branch
principal. O Codecov não sofre disso.

### 2.4 Actions de terceiro: fixe por SHA, não por tag

O Sonar levanta `Use full commit SHA hash for this dependency` em todo
`uses:` de terceiro preso a uma tag. Não é ruído: tag e branch são móveis, e
quem publica o action pode reapontá-los para outro commit sem que nada mude
no chamador. O SHA é a única referência imutável.

```yaml
      # errado
      uses: SonarSource/sonarqube-scan-action@v8
      # certo — o comentário diz a versão, o SHA é o que roda
      uses: SonarSource/sonarqube-scan-action@22918119ff8e1ca75a623e15c8296b6ea4fbe28f # v8.2.1
```

O `actions/*` não é levantado (o Sonar isenta a organização do próprio
GitHub), então a regra só morde o que vem de fora: hoje o Codecov e o Sonar.
Ambos já estão fixados neste repositório, o que cobre todos os projetos que
consomem o `python-django.yml` — **menos os jobs que o chamador escreve
sozinho**. O `site_stolben` tem um job `sonar` próprio no `ci.yml`, porque o
`static-site.yml` não traz Sonar; é ali que a regra reaparece.

Para descobrir o SHA de uma versão:

```bash
# tag leve
gh api repos/OWNER/ACTION/git/ref/tags/vX.Y.Z -q .object.sha
# tag anotada (o comando acima devolve type=tag): dereferencie
gh api repos/OWNER/ACTION/git/tags/<sha do objeto tag> -q .object.sha
```

Pin sem Dependabot é dívida, e não segurança: congela a versão para sempre e
ninguém repara. Por isso este repositório também tem `.github/dependabot.yml`
com o ecossistema `github-actions` — a mesma entrada que os projetos já
tinham para acompanhar o pin de `rigst/ci`.

### 2.5 Ferramenta do CI se fixa; dependência do projeto, não

O Sonar também levanta `S8544` (versão não travada) e `S8541` (sem
`--only-binary :all:`) em `pip install`. Os dois valem para as **ferramentas
que o pipeline instala** — ruff, mypy, pytest, bandit, pip-audit,
pip-licenses, cyclonedx-bom, liccheck, playwright, djlint. Elas decidem se um
PR passa ou reprova: sem pino, a análise muda de resultado sem ninguém ter
mudado código, e o autor do PR leva a culpa por um bump de terceiro.

O padrão é `env:` no passo e `==` na instalação:

```yaml
      - name: Instalar ruff
        env:
          RUFF_VERSION: "0.16.7"
        run: |
          pip install --only-binary :all: "ruff==${RUFF_VERSION}"
```

Onde a ferramenta convive com o requirements do projeto, ela é instalada
**antes** dele: assim, se o projeto fixar a própria versão de `pytest`, a
dele vence. O pino do pipeline é o piso para quem não fixa, e não uma
imposição sobre quem fixa. Hoje só o `dojo` (pytest e companhia) e o
`sistema_trilhas` (playwright) fixam — e nos mesmos números.

**O `pip install -r` do requirements do projeto fica de fora, de propósito.**
Ali a versão já está fixada no arquivo do projeto — o Sonar só não enxerga —
e `--only-binary :all:` quebraria de verdade: o `ofxparse` do `sistema_arq`
só publica sdist. Esses achados são ruído da regra, não passivo; não tente
zerar a contagem.

Antes de subir um pino, confirme que a versão resolve só com wheel:

```bash
python3 -m venv /tmp/tv && /tmp/tv/bin/pip install \
  --only-binary :all: --dry-run --report - FERRAMENTA
```

---

## 3. Deploy de rotina

Vale para os projetos Django em `/var/www`, servidos por systemd + Gunicorn com
virtualenv. **Não há Docker em produção**, apesar de algum `DEPLOY.md` antigo
descrever esse modelo.

Layout: `sistema_trilhas` fica direto em `/var/www/sistema_trilhas`;
`sistema_arq` usa `/var/www/sistema_arq/current` com `venv/` e `shared/.env` ao
lado.

### 3.1 Antes de puxar

```bash
D=/var/www/PROJETO
git -C $D fetch origin
git -C $D status -sb                       # quantos commits atrás, o que está modificado
git -C $D rev-parse --short HEAD           # ANOTE: é o ponto de rollback
git -C $D diff --name-only HEAD..origin/main -- '*/migrations/*'   # vazio = sem migração
git -C $D diff --name-only HEAD..origin/main -- requirements.txt   # vazio = sem pip install
git -C $D diff --name-only HEAD..origin/main -- 'static/*' 'templates/*'
```

Com migração no meio, gere backup do banco antes. Sem migração, o deploy é
código puro e o rollback é trivial.

Se `status` acusar arquivo modificado, confirme que o conteúdo já está publicado
antes de descartar:

```bash
git -C $D diff --quiet origin/main -- CAMINHO && echo "idêntico ao publicado — seguro descartar"
git -C $D checkout -- CAMINHO
```

### 3.2 Puxar e verificar

```bash
git -C $D pull --ff-only origin main
```

Os comandos do Django precisam do ambiente de produção, e cada projeto o
carrega de um jeito:

```bash
# sistema_trilhas — carrega .env sozinho via python-dotenv; basta os settings
cd /var/www/sistema_trilhas
DJANGO_SETTINGS_MODULE=config.settings.production ./venv/bin/python manage.py check --deploy
DJANGO_SETTINGS_MODULE=config.settings.production ./venv/bin/python manage.py migrate --check

# sistema_arq — lê do ambiente do systemd; exporte o .env compartilhado
cd /var/www/sistema_arq/current
set -a && . /var/www/sistema_arq/shared/.env && set +a
/var/www/sistema_arq/venv/bin/python manage.py check --deploy --fail-level ERROR
/var/www/sistema_arq/venv/bin/python manage.py migrate --check
```

`migrate --check` sai diferente de zero se houver migração não aplicada — é a
confirmação de que o banco está no ponto do código.

Se `static/` mudou:

```bash
DJANGO_SETTINGS_MODULE=config.settings.production ./venv/bin/python manage.py collectstatic --noinput
```

### 3.3 Reiniciar

```bash
sudo systemctl restart trilhas.service trilhas_celery.service
sudo systemctl restart sistema_arq.service sistema_arq_celery.service sistema_arq_celerybeat.service

systemctl is-active trilhas.service
curl -s -o /dev/null -w "%{http_code}\n" https://trilhas.stolben.com
```

Site estático (`site_stolben`) não tem serviço: o nginx serve os arquivos do
diretório, e o `pull` já concluiu o deploy.

### 3.4 Rollback

Sem migração no meio, é voltar o código e reiniciar:

```bash
git -C $D reset --hard SHA_ANOTADO
sudo systemctl restart SERVICO
```

Com migração aplicada, não reverta a migração às cegas: restaure banco e mídia
do mesmo ponto no tempo.

### 3.5 Quando o CD falha por "Connection timed out"

Não re-execute às cegas, e não alargue retry: já foi tentado e não funciona.

Medição de 135 tentativas de deploy entre 30/08 e 12/09/2026: 127 limpas, 8
com timeout de conexão (5,9%). Nas 8, o número de retries bateu **exatamente**
no teto da política vigente — 3, 4, 4, 4, 4, 4, 5, 5. Nenhuma com 1 ou 2, que
seriam os casos em que insistir salvou o deploy. Repetir dentro do mesmo job
teve **0 de aproveitamento em 8 oportunidades**.

O descarte acompanha o **IP de origem do runner**, não o relógio. Descartado
no host, com dados: zero `[UFW BLOCK]` em `DPT=22` no dia, zero ban do
fail2ban, nenhum registro AAAA (logo sem IPv6 quebrado para cair), e o sshd
aceitando outros runners no MESMO segundo em que um levava timeout. Rajada
também não explica: rajadas de 9, 8 e 7 deploys passaram inteiras.

Runner novo funcionou 8 de 8, sempre de primeira. Desde 12/09/2026 o
`deploy-django.yml` e o `deploy-static.yml` fazem isso sozinhos: três jobs
encadeados, cada um numa máquina nova, e um job `resultado` que fica verde se
qualquer um deles conseguiu.

Se os **três** falharem por conexão, aí sim é sinal de algo no host — confira
antes de re-executar:

```bash
sudo journalctl -u ssh --since "-20min" | grep "Accepted publickey"
sudo journalctl --since "-20min" | grep "\[UFW" | grep "DPT=22 "
```

A causa de 5,9% dos IPs de runner serem inalcançáveis continua **aberta**, e
está acima do host. É assunto para o provedor do VPS; o encadeamento contorna.

---

## 4. Ordem recomendada num projeto novo

1. Chamador com tudo em `soft-fail` → primeira execução → medir o passivo
2. Zerar `ruff` (é o mais rápido: `ruff check --fix` e `ruff format`)
3. Fazer o `pytest` coletar e passar
4. Retirar do `soft-fail` o que já estiver limpo
5. `CODECOV_TOKEN`, depois `SONAR_TOKEN`
6. Proteção de branch exigindo `ci / CI`
7. Deploy
8. Conformidade (seção 5), na ordem barato → caro

---

## 5. Ligar as checagens de conformidade

As etapas 8 a 12 (`licencas`, `sbom`, `lock`, `e2e`, `a11y`) vêm desligadas.
Ligue **uma por vez**, na ordem abaixo — é a ordem do custo de adoção, não a
da importância.

### 5.0 As duas que não pedem nada do projeto

`licencas` e `sbom` funcionam em qualquer repositório sem preparação:

```yaml
      run-licencas: true
      run-sbom: true
      soft-fail: "licencas"     # até o primeiro relatório sair limpo
```

Se o `liccheck` reprovar, leia o achado antes de mexer na política. Só há dois
desfechos legítimos, e nenhum deles é afrouxar o nível:

1. a licença é compatível com AGPL-3.0, mas está escrita numa forma que a
   normalização não reconhece → acrescente a **string literal** em
   `configs/liccheck.ini`, com o motivo em comentário, e publique o `rigst/ci`;
2. a licença não é compatível → o pacote sai. Trocar de dependência é o
   trabalho; não existe configuração que resolva isso.

### 5.1 Converter faixa em pin exato

Pré-requisito do `lock`, e correção de um problema que já custou CVE viva em
produção: **faixa não atualiza nada sozinha**. `Django>=6.0,<7.0` só deixa uma
versão nova entrar quando alguém roda `pip install -U`; até lá o venv fica onde
está, com o `requirements.txt` parecendo saudável.

Parta do que está instalado em produção, não do que o arquivo diz — é a versão
que roda hoje, então converter para ela não muda comportamento nenhum:

```bash
/var/www/PROJETO/venv/bin/pip freeze | sort > /tmp/prod.txt
grep -iE '^(django|celery|redis)==' /tmp/prod.txt     # confira as principais
```

Reescreva o `requirements.txt` com `==` **apenas nas dependências diretas** —
as transitivas ficam para o lock, e listá-las à mão vira manutenção eterna.
Preserve os comentários: eles explicam por que cada pacote está ali.

Confirme que nada mudou, e só então gere o lock:

```bash
cd /caminho/do/clone/do/projeto
python -m venv /tmp/v && /tmp/v/bin/pip install -q -r requirements.txt
diff <(/tmp/v/bin/pip freeze | sort) /tmp/prod.txt     # deve sair vazio ou quase

# Os dois scripts moram no rigst/ci e não são versionados no projeto; rodam
# na raiz do projeto, sobre o requirements.txt dele.
python ~/ci/scripts/gerar_lock.py --python-version 3.12
python ~/ci/scripts/conferir_lock.py
```

`--python-version` é a versão **de produção**, não a da sua máquina: resolver
no 3.12 e instalar no 3.14 pode dar conjuntos diferentes, e sob
`--require-hashes` a diferença vira falha de build em vez de aviso. Se as duas
divergirem, informe também `lock-python-version` no chamador.

Pacote publicado só como sdist precisa sair da resolução:

```bash
python ~/ci/scripts/gerar_lock.py --sdist-only ofxparse=beautifulsoup4,lxml,six
```

O cabeçalho que o script escreve no lock repete a invocação exata usada —
inclusive `--python-version` e cada `--sdist-only`. É de lá que se descobre
como regerar um lock alheio, sem adivinhar.

No chamador:

```yaml
      run-lock: true
      lock-python-version: "3.14"    # só se produção diferir do pipeline
```

A partir daí, **toda mudança em `requirements.txt` exige regerar o lock**. O
Dependabot não sabe disso — é o job `lock` que segura a divergência.

### 5.2 Primeiro teste e2e

Declare o marcador no `pytest.ini`, senão o pytest avisa que não o conhece:

```ini
markers =
    e2e: teste de ponta a ponta em navegador
```

O `live_server` do `pytest-django` sobe um servidor real; a `page` vem do
`pytest-playwright`. Comece por um caminho que prove que a pilha inteira está
de pé — roteamento, template, estáticos e JS:

```python
import pytest

@pytest.mark.e2e
def test_pagina_de_login_carrega(live_server, page):
    page.goto(f"{live_server.url}/entrar/")
    assert page.locator("form").count() == 1
```

```yaml
      run-e2e: true
      soft-fail: "e2e"
```

Um smoke test só, no começo. Suíte e2e grande envelhece mal, e a primeira
falha intermitente ensina a equipe a ignorar o vermelho.

### 5.3 Medir o passivo de acessibilidade antes de bloquear

Rode uma vez sem reprovar nada, para saber o tamanho do problema:

```yaml
      run-a11y: true
      a11y-fail-on: none
      a11y-paths: |
        /
        /entrar/
```

Baixe o artefato `a11y.json`, veja a distribuição por impacto, corrija os
`critical` e `serious` e só então aperte para `a11y-fail-on: serious`.

Rota que exige login precisa de dados semeados:

```yaml
      a11y-setup-command: python manage.py loaddata ci_a11y
```

Para site estático não há nada a configurar: `a11y-paths` vazio audita todo
`*.html` do repositório.

---

## 6. Conformidade dos venvs de produção (neste servidor)

O job `licencas` do CI audita o **repositório**. O que está instalado no
servidor diverge dele — faixa que não atualizou, transitiva que entrou sem
passar pelo arquivo, correção de CVE feita à mão que nunca voltou para o repo.
Foi assim que o `pymupdf` (AGPL-ou-comercial) chegou ao `sistema_questoes` sem
ninguém decidir nada a respeito.

Quem cobre isso é `/home/rod/scripts/ativos/conformidade_producao.sh`, no cron
às segundas, 3:40 UTC. Para cada `/var/www/*/venv` ele gera o SBOM CycloneDX e
audita as licenças **sem instalar nada no venv** — o `pip-licenses` lê de fora,
e `conferir_licencas_instaladas.py` aplica a mesma política do CI.

```bash
# rodar à mão
/home/rod/scripts/ativos/conformidade_producao.sh

# histórico de SBOM (retenção de 365 dias)
ls /home/rod/conformidade/sbom/

# o que mudou entre duas datas
diff <(jq -r '.components[]|"\(.name) \(.version)"' /home/rod/conformidade/sbom/PROJETO-DATA1.cdx.json) \
     <(jq -r '.components[]|"\(.name) \(.version)"' /home/rod/conformidade/sbom/PROJETO-DATA2.cdx.json)
```

Alerta por e-mail só quando acha algo; silêncio significa limpo — mesma
convenção do `audita_venvs_producao.sh`, que cobre CVE e roda diariamente.

**A política vem do clone em `/home/rod/ci`.** Depois de publicar uma mudança
em `configs/liccheck.ini`, rode `git -C /home/rod/ci pull`, senão o servidor
segue auditando pela lista antiga.

As ferramentas ficam em `/home/rod/conformidade/venv`, separadas tanto dos
venvs de produção quanto do `/home/rod/auditoria-venvs/venv` do `pip-audit` —
atualizar uma auditoria não pode quebrar a outra.

### 6.1 Backup offsite diário

`/home/rod/backup_diario_google_drive.sh` (symlink para
`scripts/ativos/`, cópia versionada em
[`servidor/backup_diario_google_drive.sh`](servidor/backup_diario_google_drive.sh)),
no cron às 02:55 UTC: roda o `backup_postgres.sh` dos nove apps, empacota código,
media e config de infraestrutura, grava um manifest com sha256 de tudo, manda
para `gdrive:Backups/srv1553321/YYYY-MM-DD/`, confere por checksum que chegou
íntegro e só então grava `backups_offsite/last_success.txt`.

O dump de cada app sai do [`servidor/backup_postgres.sh`](servidor/backup_postgres.sh),
**cópia única servida aos nove apps**. O script descobre o layout pelo diretório
onde ele próprio está:

| layout | onde o script mora | dumps | `.env` | quem chama no CD |
|---|---|---|---|---|
| `shared` | `PROJETO/shared/scripts/` | `PROJETO/shared/backups/postgres` | `shared/.env` | `deploy` direto → dump vai para `predeploy/` |
| `flat` | `PROJETO/deploy/` | `/home/rod/backups/PROJETO/postgres` | `PROJETO/.env` | `sudo -n -u rod` → sem `predeploy/` |

As credenciais saem do `.env` do app: `DATABASE_URL` quando existe, senão as
chaves `DB_*`, lidas **sem sourcear** o arquivo (senha com vírgula ou ponto
quebra o `source`). Layout irreconhecível sai 1 explicando, em vez de chutar um
caminho — um `APP_ROOT` errado mandaria o dump para onde o offsite não procura,
e o backup ficaria verde sem ser copiado para o Drive.

Antes havia **nove cópias** deste arquivo, divergindo em acentos, nome de lock,
forma de ler o `.env` e presença do `-maxdepth 1` na retenção. A correção de
09/11/2026 teve de ser repetida em cinco.

```bash
# layout shared: instalar do repo (o caminho importa — crontab e sudoers
# apontam para ele literalmente)
install -m 750 -o rod -g www-data servidor/backup_postgres.sh \
  /var/www/PROJETO/shared/scripts/backup_postgres.sh

# layout flat: o arquivo é versionado em deploy/ no repo do próprio app,
# porque o CD sobrescreve o working tree a cada deploy. Ao mudar aqui, abra
# PR nos quatro: sistema_trilhas, divisor_pdf, dojo, dracma.
```

No layout flat os dumps ficam **fora do working tree** de propósito: dentro
dele, `git clean`/`git status` do deploy passariam a vê-los. O lock mora junto
dos dumps (`/home/rod/backups/PROJETO/`), não em `/tmp`, para não depender de
quem mais escreve lá.

**Falha de um app não derruba o backup dos outros.** Cada
`backup_postgres.sh` roda por `run_app_backup`, que registra o erro e segue; um
dump que não é do dia (mais de 36 h) também conta como degradação. No fim, se
houver qualquer app degradado o script manda `[BACKUP PARCIAL]`, sai 1 e **não**
grava a sentinela — a cópia parcial já está no Drive, mas o
`verifica_backup_recente.sh` das 06:00 continua cobrando até alguém resolver.

Em 07, 08 e 09/11/2026 o Drive ficou três noites sem cópia nenhuma por causa de
dois defeitos que se somaram, ambos cobertos por teste agora:

- a retenção do `backup_postgres.sh` usava `find` sem `-maxdepth 1` e descia em
  `predeploy/`, que é do usuário `deploy` e não dá write ao grupo. Quando o
  primeiro dump pré-migração completou a janela de 14 dias, o `-delete` tomou
  "Permission denied", o `find` saiu != 0 e, por `set -e`, derrubou o script —
  e com ele o offsite, que o chamava debaixo do próprio `set -e`, na primeira
  linha de `main()`: nenhum dump, nenhum tar, nada enviado. A retenção do
  `predeploy/` é do CD, que roda como `deploy` e tem permissão lá;
- o offsite usava `set -euo pipefail` **sem `-E`**, então o `trap ... ERR` não
  era herdado por `main()` e o script morreu calado nas três noites. Quem
  acusou, 3 h depois, foi só o `[BACKUP DESATUALIZADO]` do
  `verifica_backup_recente.sh`.

```bash
# rodar à mão (~2 min)
/home/rod/backup_diario_google_drive.sh
tail -20 /home/rod/backups_offsite/logs/google-drive-backup.log
cat /home/rod/backups_offsite/last_success.txt
```

Ao mudar qualquer um dos dois scripts, atualize as duas pontas: a do servidor é
a que roda, a do repo é a que se revisa e tem os testes
(`tests/test_backup_postgres.py`, `tests/test_backup_offsite.py`).

### 6.2 Teste de restauração do backup

O backup offsite (`backup_diario_google_drive.sh`, 02:55) só conferia
`pg_restore -l` e o checksum do upload: listar o índice de um dump não prova
que ele vira banco de novo. Quem prova é
`/home/rod/scripts/ativos/testa_restauracao_backup.sh` (cópia versionada em
[`servidor/testa_restauracao_backup.sh`](servidor/testa_restauracao_backup.sh)),
no cron às segundas, 04:30 UTC:

1. baixa o manifest mais recente **do Drive** (a cópia que valeria num
   desastre) e tira dele a lista dos dumps daquele run;
2. baixa só esses dumps e confere o sha256 de cada um contra o manifest;
3. sobe um PostgreSQL 16 **descartável** como o usuário rod (`initdb` em
   `/tmp`, só socket unix, porta 54329, sem TCP) — nada encosta no Postgres de
   produção e não precisa de sudo;
4. restaura cada dump num banco novo com `--exit-on-error` e confere: toda
   tabela com dados do índice existe, `django_migrations` não está vazia e o
   banco tem linhas;
5. derruba o cluster, apaga tudo e grava `backups_offsite/last_restore_ok.txt`.

Falha = e-mail `[RESTAURAÇÃO FALHOU]` para `alertas@stolben.com`, com a lista do
que quebrou. O `verifica_backup_recente.sh` (diário, 06:00) também alerta se a
sentinela passar de 8 dias — cobre o caso de o teste parar de rodar.

**A lista de dumps vem do manifest, não do `ls` da pasta.** A pasta do dia pode
ter mais de um run (backup re-executado à mão), e os nomes não dizem de qual run
cada dump é: o timestamp no nome é o do `pg_dump` daquele banco, e num mesmo run
eles variam alguns segundos. Conferir todos os dumps da pasta contra o manifest
mais novo quebrava de duas formas: os dumps do run antigo não constam nele, e o
conjunto deixaria de ser coerente (bancos de momentos diferentes).

Três defeitos corrigidos em 09/11/2026, todos cobertos por
`tests/test_restauracao_backup.py`:

- com dois runs na pasta, o `grep` do sha256 não achava os dumps do run antigo,
  saía 1 e — sob `set -Eeuo pipefail` — disparava o trap ERR: a falha chegava
  como `erro inesperado na linha 96`, sem dizer o que estava errado;
- a checagem "nenhuma pasta datada" era **inalcançável**: o `grep` do
  `rclone lsf` sem match já havia disparado o trap. Remote vazio dava a mesma
  mensagem opaca;
- saída antecipada com código 0 (lock já tomado) caía no ramo de sucesso e
  **gravava a sentinela sem ter restaurado nada** — o verificador diário
  passaria a ver uma prova de restauração que nunca aconteceu e ficaria calado
  por mais 8 dias. Agora só a conclusão real libera a sentinela.

```bash
# rodar à mão (~20 s para os 9 apps)
/home/rod/scripts/ativos/testa_restauracao_backup.sh
tail -12 /home/rod/backups_offsite/logs/restore-test.log
```

Primeira execução (06/11/2026): os 9 dumps do Drive restauraram, contagem de
migrações igual à de produção. Prova de que reprova: com um dump truncado num
remote local (`RCLONE_REMOTE=/caminho`, `PORTA_TESTE=54328` e um `msmtp` falso
no `PATH`), o script sai 1, acusa o sha256 e o `pg_restore` e não grava a
sentinela. É esse mesmo arranjo que `tests/test_restauracao_backup.py` usa.

Ao mudar o script, atualize os dois: o do servidor é o que roda, o do repo é o
que se revisa.

### 6.3 Produção igual à main

O CD só roda depois do CI da main, e o CI da main só roda se o merge gerar
evento de push. Duas vezes esse evento não veio (sistema_vetorial em 02/09,
sistema_arq #65 em 06/11): sem CI, sem deploy, e o servidor ficou para trás em
silêncio.

`/home/rod/scripts/ativos/confere_main_producao.py` (cópia em
[`servidor/confere_main_producao.py`](servidor/confere_main_producao.py)), no
cron diário às 07:00 UTC, compara o `HEAD` de cada app em `/var/www` com a main
no GitHub:

- igual: silêncio;
- commit da main com menos de 2 h: espera (CI/CD ainda rodando);
- main sem nenhuma execução de CI: **dispara o CI** (`workflow_dispatch`, o
  botão que o `ci.yml` dos apps tem para isso) e avisa. O deploy só segue se o
  CI passar, pelos portões de sempre;
- CI falhou, CD não rodou ou CD falhou: avisa com o link, sem mexer em nada.

O aviso é um e-mail `[PRODUÇÃO ≠ MAIN]` para `alertas@stolben.com`; o log fica
em `scripts/ativos/logs/confere_main_producao.log`. Para conferir sem e-mail nem
disparo: `confere_main_producao.py --seco`.

---

## 7. Deploy contínuo (CD)

Automatiza a seção 3 (deploy de rotina): a partir do momento em que este
workflow é adotado, todo push em `main` que passar no CI é implantado
sozinho. Existe um único usuário `deploy` no servidor, compartilhado por
todos os apps — o que muda de um app para outro é a chave SSH (uma por app,
gerada aqui) e o `deploy/cd-deploy.sh` (versionado no próprio projeto).

### 7.1 Criar o usuário `deploy` (uma vez, serve para todos os apps)

```bash
sudo adduser --system --shell /bin/bash --home /home/deploy --ingroup www-data --disabled-password deploy
```

**O shell precisa ser `/bin/bash` (nunca `/usr/sbin/nologin`)**: o comando
forçado do `authorized_keys` (seção 7.3) é executado pelo shell da própria
conta — um shell "nologin" recusa rodar qualquer comando, inclusive o
forçado, e o SSH de deploy simplesmente para de funcionar, sem aviso.

O grupo `www-data` é o mesmo que `rod` já usa: os diretórios de app
(`rod:www-data`, a maioria `2775` com setgid) já ficam graváveis por
`deploy` sem precisar mudar dono nem permissão de nada existente. Confirme
por app antes de depender disso:

```bash
sudo -u deploy touch /var/www/PROJETO/current/.teste && sudo -u deploy rm /var/www/PROJETO/current/.teste
```

(Para checkout direto — sem `current/` — teste na raiz do projeto.)

### 7.1.1 `ExecReload` na unidade web (uma vez por app)

O CD usa `systemctl reload` no serviço que serve HTTP — SIGHUP faz o
gunicorn trocar os workers sem derrubar o socket de escuta, zero downtime
de verdade, em vez de reiniciar (que tem uma janela real de 502 enquanto os
workers novos sobem — visto no piloto). Sem `ExecReload=` na unit, `systemctl
reload` falha na hora (`systemd` não sabe como recarregar um `Type=simple`
sem essa diretiva). Adicione, logo depois do bloco `ExecStart=` (que pode
ter continuação de linha com `\` — insira depois da última):

```ini
ExecReload=/bin/kill -s HUP $MAINPID
```

```bash
sudo systemctl daemon-reload
# confirma que é reload de verdade, não restart disfarçado:
antes=$(systemctl show -p MainPID --value PROJETO.service)
sudo systemctl reload PROJETO.service
depois=$(systemctl show -p MainPID --value PROJETO.service)
[ "$antes" = "$depois" ] && echo "OK: mesmo master, reload gracioso"
```

Só o serviço **web** usa `reload`. Celery (worker/beat) continua com
`restart` — não serve HTTP ao vivo, então a janela de restart não é visível
pra ninguém, e `reload` não traz benefício ali.

### 7.1.2 Exceção: upgrade do próprio gunicorn exige `restart`

SIGHUP faz o mestre do gunicorn reciclar os workers, mas **não reexecuta o
mestre**: o processo continua com o binário e o código que carregou no boot.
Um `pip install` que sobe a versão do gunicorn entra no venv e nunca entra em
vigor — o `systemctl reload` do CD retorna 0, o deploy fica verde, e a versão
antiga segue servindo até o próximo restart por outro motivo. Foi assim que o
`sistema_arq` passou meses com o gunicorn atualizado só em disco.

Por isso o `cd-deploy.sh` decide entre `reload` e `restart` a cada deploy. A
decisão pergunta à **realidade do servidor**, e não ao diff do git:

```bash
  gunicorn_antes="$(versao_instalada gunicorn)"
  "$VENV/bin/pip" install -r requirements.txt
  gunicorn_depois="$(versao_instalada gunicorn)"
  ...
  if [[ "$gunicorn_antes" != "$gunicorn_depois" ]] || gunicorn_mais_novo_que_o_mestre; then
    sudo systemctl restart "$WEB_SERVICE"
  else
    sudo systemctl reload "$WEB_SERVICE"
  fi
```

São duas perguntas, e cada uma cobre um buraco da outra:

1. **A versão instalada mudou agora?** `versao_instalada` lê a metadata do
   pacote (`importlib.metadata`), e não a saída de `gunicorn --version`, para
   não depender do formato do CLI.
2. **O pacote é mais novo que o processo que o carregou?**
   `gunicorn_mais_novo_que_o_mestre` compara o `mtime` do diretório do pacote
   com o `ActiveEnterTimestamp` da unit. Isso pega o drift deixado por um
   deploy anterior que instalou sem reiniciar — inclusive o do `sistema_arq`,
   que a primeira pergunta sozinha não pegaria.

**Uma versão anterior desta seção diffava o git** (`git diff "HEAD..$sha" --
requirements.txt | grep '^[+-]gunicorn'`). Não use: o `git merge --ff-only`
acontece no meio do script, então numa **reexecução depois de uma falha**
pós-merge o `HEAD` já é o `$sha`, o diff sai vazio, o `pip install` é pulado e
o serviço leva `reload` — deploy verde sem ter aplicado nada. É o mesmo bug que
esta seção existe para evitar, só que por outra porta. Pelo mesmo motivo o
`pip install` deixou de ficar sob `if [[ -n "$tem_requirements" ]]` e passou a
rodar sempre: é idempotente, custa poucos segundos quando não há o que fazer, e
não depende de o `HEAD` ainda não ter andado.

Isso depende da linha `restart` do serviço web no sudoers (seção 7.2) — que já
existe. Se faltar, o deploy falha **depois** do merge e do `pip install`, com o
mestre antigo ainda no ar: mesmo estado de hoje, só que vermelho em vez de
silencioso. Confira com:

```bash
sudo grep restart /etc/sudoers.d/deploy-cd
```

Um deploy que troca gunicorn tem, sim, a janela de 502 do restart. É o preço de
o upgrade valer de fato — e só acontece nos bumps de gunicorn.

### 7.2 Sudoers do `deploy` — arquivo novo, nunca edite o do `rod`

`/etc/sudoers.d/deploy-cd`, uma linha por unidade systemd real (sudoers casa
por string exata; comandos com múltiplos argumentos não casam com uma regra
por unidade, por isso o script trata unidade por unidade, nunca todas de
uma vez). O serviço web ganha as duas linhas (`reload` é o que o CD usa;
`restart` fica disponível pra rollback/depuração manual sem precisar de
outra regra depois):

```
deploy ALL=(ALL) NOPASSWD: \
  /usr/bin/systemctl reload PROJETO.service, \
  /usr/bin/systemctl restart PROJETO.service, \
  /usr/bin/systemctl restart PROJETO_celery.service
```

Valide antes de instalar (`visudo -c -f` não aplica, só confere sintaxe — não
precisa que o arquivo já esteja em `/etc/sudoers.d`):

```bash
visudo -c -f /etc/sudoers.d/deploy-cd
```

Cada app novo soma as linhas das suas próprias unidades. Isso é
deliberadamente um arquivo **novo e aditivo**: o `sudo` amplo que `rod` usa
para administração interativa não muda em nada.

### 7.3 Gerar a chave e o comando forçado (uma vez por app)

```bash
APP=PROJETO
mkdir -p /tmp/cd-keys && cd /tmp/cd-keys

ssh-keygen -t ed25519 -C "cd-deploy-$APP" -f "./cd_$APP" -N ""
gh secret set CD_SSH_KEY --repo "rigst/$APP" < "./cd_$APP"

sudo install -d -m 700 -o deploy -g deploy /home/deploy/.ssh
echo "restrict,command=\"/var/www/$APP/current/deploy/cd-deploy.sh\" $(cat "cd_$APP.pub")" \
  | sudo tee -a /home/deploy/.ssh/authorized_keys > /dev/null
sudo chown deploy:deploy /home/deploy/.ssh/authorized_keys
sudo chmod 600 /home/deploy/.ssh/authorized_keys
shred -u "./cd_$APP" "./cd_$APP.pub"
```

`restrict` (OpenSSH ≥ 7.2) equivale a listar
`no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty` — mesmo
efeito, uma palavra só. Ajuste o caminho do `command=` para checkout direto
(sem `current/`).

**Não existe segunda chave para o servidor buscar código no GitHub**: os
projetos deste ecossistema são públicos, então `cd-deploy.sh` busca via HTTPS
anônimo (`git fetch https://github.com/rigst/PROJETO.git main`), sem
credencial nenhuma e sem tocar no remote `origin` (SSH) que `rod` usa
interativamente. Se um projeto futuro for privado, essa premissa cai — volte
a avaliar uma Deploy Key dedicada nesse caso.

Capture a impressão digital do host **uma vez**, fora do workflow — nunca via
`ssh-keyscan` a cada execução, que seria confiar cegamente na rede a cada
deploy:

```bash
ssh-keyscan -H IP_OU_HOSTNAME_DO_VPS > /tmp/known_hosts_vps
gh variable set SSH_KNOWN_HOSTS --repo "rigst/$APP" < /tmp/known_hosts_vps
rm /tmp/known_hosts_vps
```

### 7.4 `deploy/cd-deploy.sh` no projeto

Versionado no próprio app, ao lado dos outros artefatos de `deploy/`. Roda
inteiro como o usuário `deploy` — só o reload/restart no fim precisa de
`sudo` (seção 7.2).

**Antes de copiar o esqueleto, confira como o projeto carrega o `.env`** —
`grep -n "load_dotenv" config/settings*.py config/settings/*.py`:

- **Systemd injeta via `EnvironmentFile=`** (`sistema_arq`, `financas`,
  `orcamentos`, `questoes`, `vetorial`): `manage.py` só enxerga
  `DATABASE_URL`/etc. se o bash exportar — use o esqueleto abaixo como está,
  com `source "$ENV_FILE"`.
- **O próprio `config/settings/base.py` chama `load_dotenv()`** (`dojo`,
  `sistema_trilhas`, `divisor_pdf` — checkout direto): o Django lê o `.env`
  sozinho a partir do `cwd`, então **não dê `source` nele em bash** —
  descubra em `sistema_trilhas` (`DEFAULT_FROM_EMAIL="Nome <e@ma.il>"`,
  sintaxe válida pro python-dotenv e inválida pro bash: `syntax error near
  unexpected token 'newline'`, sem nenhuma outra pista no log). O único
  motivo real pra exportar algo é `DJANGO_SETTINGS_MODULE`, que o systemd só
  injeta no processo do gunicorn (`Environment=`), nunca em comandos ad-hoc
  via SSH — vira `EXTRA_ENV="DJANGO_SETTINGS_MODULE=config.settings.production"`,
  e a linha `source`/`ENV_FILE` inteira some do script.

Esqueleto para o primeiro caso (variáveis do topo são o que muda de um app
para outro):

```bash
#!/usr/bin/env bash
set -euo pipefail

APP_DIR=/var/www/PROJETO/current
FETCH_URL=https://github.com/rigst/PROJETO.git
VENV=/var/www/PROJETO/venv
ENV_FILE=/var/www/PROJETO/shared/.env
WEB_SERVICE=PROJETO.service      # reload (SIGHUP) — precisa de ExecReload, seção 7.1.1
OTHER_SERVICES=()                # celery etc., restart — array vazio se não houver
HEALTH_URL=""            # vazio pula o smoke-test
HEALTH_HEADER=""         # NUNCA um token literal aqui — monta depois do source do .env (ver abaixo)
BACKUP_SCRIPT=""         # caminho do backup_postgres.sh, se existir
EXTRA_ENV=""             # variáveis extras, ex.: "DJANGO_ENV=production"
LOCK_FILE=/tmp/PROJETO_cd_deploy.lock

main() {
  local sha
  sha="$(printf '%s' "${SSH_ORIGINAL_COMMAND:-}" | awk '{print $2}')"
  [[ "$sha" =~ ^[0-9a-f]{7,40}$ ]] || { echo "SHA inválido: '$sha'"; exit 1; }

  cd "$APP_DIR"
  git fetch "$FETCH_URL" main
  git merge-base --is-ancestor "$sha" FETCH_HEAD \
    || { echo "SHA não é ancestral do main remoto: $sha"; exit 1; }

  local antes; antes="$(git rev-parse HEAD)"

  local tem_migracao tem_requirements
  tem_migracao="$(git diff --name-only "HEAD..$sha" -- '*/migrations/*')"
  tem_requirements="$(git diff --name-only "HEAD..$sha" -- requirements.txt)"

  [[ -n "$tem_migracao" && -n "$BACKUP_SCRIPT" ]] && "$BACKUP_SCRIPT"

  git merge --ff-only "$sha"

  [[ -n "$tem_requirements" ]] && "$VENV/bin/pip" install -r requirements.txt

  set -a
  source "$ENV_FILE"
  [[ -n "$EXTRA_ENV" ]] && eval "export $EXTRA_ENV"
  set +a

  # Token de healthz (se o app tiver um) sai do .env recém-carregado, nunca
  # de uma linha fixa no topo do script — ver armadilha 7.7 (gitleaks pegou
  # um token de verdade hardcoded aqui num app real).
  [[ -n "${DJANGO_HEALTHZ_TOKEN:-}" ]] && HEALTH_HEADER="X-Healthz-Token: $DJANGO_HEALTHZ_TOKEN"

  "$VENV/bin/python" manage.py check --deploy --fail-level ERROR
  "$VENV/bin/python" manage.py migrate --check || "$VENV/bin/python" manage.py migrate
  "$VENV/bin/python" manage.py collectstatic --noinput

  sudo systemctl reload "$WEB_SERVICE"
  for unidade in "${OTHER_SERVICES[@]}"; do
    sudo systemctl restart "$unidade"
  done

  if [[ -n "$HEALTH_URL" ]]; then
    # Com reload o socket nunca cai, então isto deveria passar de primeira —
    # o retry fica como rede de segurança, não porque se espera precisar
    # dele. Numa unidade sem ExecReload (só restart), sem o retry um deploy
    # bom seria reportado como falho por pura corrida (visto no piloto: 502
    # na hora, 200 dois segundos depois).
    local codigo
    for _ in 1 2 3 4 5; do
      codigo="$(curl -s -o /dev/null -w '%{http_code}' ${HEALTH_HEADER:+-H "$HEALTH_HEADER"} "$HEALTH_URL")"
      [[ "$codigo" =~ ^[23][0-9][0-9]$ ]] && break   # 2xx/3xx: app sem /healthz/ pode redirecionar a home pro login
      sleep 2
    done
    [[ "$codigo" =~ ^[23][0-9][0-9]$ ]] || {
      echo "Smoke-test falhou ($codigo). Rollback: git -C $APP_DIR reset --hard $antes"
      exit 1
    }
  fi

  echo "Deploy de $sha concluído (era $antes)."
}

(
  flock -n 9 || { echo "Deploy já em andamento, saindo."; exit 1; }
  main "$@"
) 9>"$LOCK_FILE"
```

Diff de migrations/requirements sempre **antes** do `merge --ff-only` — depois
já é tarde, `HEAD` vira igual ao remoto. O corpo inteiro fica dentro de
`main()`, lido para memória antes de rodar: protege contra o próprio `git
merge` reescrever o arquivo enquanto ele está em execução.

Variações por layout:
- **Checkout direto** (sem `current/`): `ENV_FILE=$APP_DIR/.env`.
- **Site estático**: script mínimo, só `git fetch "$FETCH_URL" main &&
  git merge --ff-only "$sha"` dentro do mesmo `main()`/`flock`.
- Apps sem `manage.py check`/`migrate --check` de sentido (nenhum Django
  neste ecossistema hoje) ajustam essa etapa central; o resto do esqueleto
  vale igual.

### 7.5 O chamador (`deploy.yml`) e o teste antes de confiar nele

```yaml
name: CD

on:
  workflow_run:
    workflows: ["CI"]
    types: [completed]

jobs:
  deploy:
    if: >
      github.event.workflow_run.conclusion == 'success' &&
      github.event.workflow_run.head_branch == 'main' &&
      github.event.workflow_run.event == 'push'
    uses: rigst/ci/.github/workflows/deploy-django.yml@<SHA fixo>  # v1
    secrets:
      CD_SSH_KEY: ${{ secrets.CD_SSH_KEY }}
    with:
      ssh-host: "app.stolben.com"
```

Fixe por SHA, não `@v1` solto — este workflow tem acesso a credenciais de
produção. O nome em `workflows:` é o `name:` do workflow de CI **daquele**
projeto — a maioria chama `CI`, mas confira (`dojo`, por exemplo, chama
`testes`).

Antes de depender do gatilho automático, teste de ponta a ponta com
`workflow_dispatch`:

```bash
# temporariamente, troque o "on:" do deploy.yml por:
#   on: workflow_dispatch
gh workflow run deploy.yml --repo rigst/PROJETO
gh run watch --repo rigst/PROJETO
```

Corrija o que aparecer, só então troque para `workflow_run`.

**Bootstrap**: o primeiro merge do `deploy.yml` com `workflow_run` em `main`
não dispara nada sozinho — o evento só passa a existir a partir do *próximo*
push em `main`, depois que o próprio `deploy.yml` já estiver lá. Um commit
trivial subsequente confirma o disparo automático de verdade.

### 7.6 Verificação pós-adoção

```bash
systemctl show -p MainPID --value UNIDADE   # deve ser o mesmo de antes do deploy (reload, não restart)
git -C /var/www/PROJETO/current log -1      # SHA bate com o que passou no CI
curl -s -o /dev/null -w '%{http_code}\n' https://app.stolben.com
sudo -n -l -U deploy                        # só as linhas de reload/restart deste app
sudo -n -l -U rod                           # idêntico a antes — nada mudou pra rod
```

### 7.7 Armadilhas encontradas no piloto (sistema_arq)

Nenhuma delas apareceu no design — só rodando de verdade. Todas resolvidas
uma vez, para os 9 apps, no piloto original; um app novo pode esbarrar nas
mesmas se pular alguma etapa.

**Chave privada recusada com "error in libcrypto"**, mesmo sendo a chave
certa (funciona perfeitamente fora do Actions). Causa: a expressão `${{
secrets.X }}` do Actions corta a quebra de linha final ao interpolar um
secret multilinha, e uma chave OpenSSH sem `\n` depois de `-----END OPENSSH
PRIVATE KEY-----` é recusada pelo libcrypto com um erro que não aponta pra
causa real. Correção: grave com `printf '%s\n'`, nunca `printf '%s'` — seguro
mesmo que o secret já traga a quebra de linha (o parser tolera uma linha em
branco a mais no fim, não tolera nenhuma faltando).

**`fatal: detected dubious ownership in repository`**: git recusa operar num
repo cujo dono (`rod`) difere de quem roda o comando (`deploy`). Precisa da
exceção por caminho, rodada como `deploy` (`git config --global --add
safe.directory CAMINHO`) — não existe atalho por wildcard nem por dono.

**`error: cannot open '.git/FETCH_HEAD': Permission denied`** (e depois, o
mesmo padrão em arquivos da árvore de trabalho e de `staticfiles/`): o
diretório `.git` — e, historicamente, partes do checkout e do
`staticfiles/` — foi populado sem o bit setgid, então arquivos que `git`
recria a cada fetch (ou que `collectstatic` reescreve) saem com o grupo
primário de quem rodou o comando naquele dia (`rod`, grupo `rod`), não
`www-data`. `deploy`, membro de `www-data` mas não de `rod`, não consegue
escrever neles. Correção, por app, rodada como `rod` (que já é dono de tudo
isso e membro de `www-data`, então não precisa de sudo):

```bash
for dir in .git . shared/staticfiles; do   # ajuste os caminhos pro layout do app
  cd "/var/www/PROJETO/current/$dir" 2>/dev/null || continue
  chgrp -R www-data .
  find . -type d -exec chmod g+ws {} +   # setgid: todo arquivo NOVO já nasce com o grupo certo
  find . -type f -exec chmod g+w {} +
done
```

Rode isso **antes** do primeiro dry-run de cada app novo — pula o ciclo
inteiro de "falha, descobre o caminho que faltou, corrige, tenta de novo".
Exclua `venv/` (tem dono e ciclo de vida próprios) e qualquer `.env` (ver
próximo item — write não é o que falta ali).

**`.env` ilegível pelo `deploy`** (ou, num caso, legível por *qualquer*
usuário do sistema): o padrão correto é `640 rod:www-data` — `deploy` só
precisa *ler* (o script faz `source`, nunca escreve), e nem todo app tinha
isso; alguns estavam `600 rod:rod` (nem `deploy` lê) e um estava `664
rod:rod` (mundo-legível, sem querer, porque `rod` não é o dono do grupo
`www-data`). Corrigido nos 9 de uma vez:

```bash
chgrp www-data /var/www/PROJETO/.env-ou-shared/.env
chmod 640 /var/www/PROJETO/.env-ou-shared/.env
```

**Timeout intermitente de SSH do runner pro servidor** (`Connection timed
out`, ~2 minutos), sem fail2ban nem firewall envolvidos — confirmado com
`fail2ban-client status sshd` (zero banidos) e `ufw status` (porta 22 liberada
geral). É a rota de rede entre o pool de runners hospedados e este VPS
engasgando de vez em quando, não um bloqueio ativo. `deploy-django.yml` e
`deploy-static.yml` já cobrem isso com até 3 tentativas e `ConnectTimeout=15`
— mas o retry olha o **stderr do cliente ssh**, nunca só o código de saída:
um `cd-deploy.sh` que roda e falha de verdade (migration ruim, smoke-test
vermelho) também sai com código diferente de zero, e repetir *isso* seria
pior, não melhor (poderia colidir com o `flock` do próprio deploy anterior,
por exemplo). Nada a fazer num app novo — já vem pronto no workflow
reutilizável.

**`source "$ENV_FILE"` explode com `syntax error near unexpected token
'newline'`, sem mais nenhuma pista**: o `.env` de `sistema_trilhas` tem
`DEFAULT_FROM_EMAIL="Nome <e@ma.il>"` (às vezes sem aspas nos apps mais
antigos) — válido pro parser do python-dotenv, inválido pro bash, que lê
`<e@ma.il>` como redirecionamento de um arquivo chamado assim. Só acontece
nos apps de checkout direto que já chamam `load_dotenv()` no próprio
`config/settings/base.py` — e nesses o `source` nunca foi necessário pra
começo de conversa (ver 7.4). Descubra isso **antes** do primeiro dry-run,
não depois de decifrar o erro.

**O retry de conexão (7.5) não retentava de verdade** — sintoma: falha em
~15s (o `ConnectTimeout`), `exit 255`, **zero** saída no log, nenhuma
tentativa 2 ou 3. Causa: `deploy-django.yml`/`deploy-static.yml` viviam sob
`bash -e` (o padrão do `run:` do Actions), e `saida="$(ssh ...)"; codigo=$?`
solto **dispara o errexit na própria atribuição** quando o `ssh` falha — o
script morre ali, antes de `codigo=$?` sequer rodar. A correção (já aplicada
no workflow reutilizável, nada a fazer num app novo) é testar a atribuição
como condição de um `if`, a exceção documentada do `-e`:

```bash
if saida="$(ssh ... 2>&1)"; then codigo=0; else codigo=$?; fi
```

**`gitleaks` reprovou o CI com "generic-api-key" em `deploy/cd-deploy.sh`**:
o token real de `X-Healthz-Token` (copiado do `.env` pra testar o
smoke-test) foi hardcoded direto no `HEALTH_HEADER`, um arquivo git-tracked
— achado correto do scanner, não falso positivo. O esqueleto em 7.4 já
resolve isso lendo `DJANGO_HEALTHZ_TOKEN` do próprio `.env` depois do
`source`, nunca escrevendo o valor no script. Vale mesmo quando o token
ainda é o placeholder do `.env.example` (não é segredo de verdade, mas
hardcoded do mesmo jeito ensina o hábito errado).

**Smoke-test reprova um deploy bom** (502 na hora, 200 dois segundos depois):
o `curl` do healthcheck rodava uma vez só, logo após o `systemctl restart` —
tempo insuficiente pro gunicorn terminar de subir os workers. O esqueleto em
7.4 já tenta até 5 vezes com 2s de intervalo antes de desistir. A causa raiz
foi resolvida depois, na raiz: `reload` (7.1.1) em vez de `restart` no
serviço web elimina a corrida por completo, já que o socket nunca cai — o
retry no smoke-test virou rede de segurança, não a correção principal.

**Lock file em `/tmp` com dono errado, depois de testar o script à mão como
`rod` antes do primeiro dry-run real**: `/tmp` é world-writable (sticky bit),
mas uma vez que `/tmp/PROJETO_cd_deploy.lock` existe com um dono, só esse
dono consegue abri-lo pra escrita — e é exatamente isso que o `flock` faz
(`9>"$LOCK_FILE"`). Testar o script localmente como `rod` antes de o
`deploy` nunca ter rodado cria o arquivo como `rod:rod`; a primeira execução
de verdade via SSH (como `deploy`) falha com `Permission denied` no próprio
`open` do descritor 9, **sem nenhuma mensagem no stdout/stderr** — o jeito
de perceber é rodar `ssh -i chave deploy@host "deploy SHA"` à mão e ler o
erro, já que o log do Actions mostra só "exit code 1" sem mais nada.
Correção: `rm -f /tmp/PROJETO_cd_deploy.lock` depois de qualquer teste local
feito como `rod`, antes do primeiro dry-run real do `deploy.yml`.

**`backup_postgres.sh` pré-existente com o mesmo problema de grupo do item
anterior**: 3 dos 4 apps que já tinham esse script antes do CD (`sistema_
financas`, `sistema_orcamentos`, `sistema_vetorial` — só `sistema_arq` já
estava certo) tinham o próprio script, e o diretório de backups/logs, com
grupo `rod` em vez de `www-data`. `deploy` não conseguia nem executar o
script. Mesma correção do item anterior, aplicada a
`shared/scripts/backup_postgres.sh`, `shared/backups/` e `shared/logs/`.
Vale até pra um `backup_postgres.sh` **recém-portado por você mesmo**: se
`shared/` não faz parte do `fix_tree` que você rodou em `current/` (é um
diretório separado, fora do checkout git), o script novo herda o grupo de
quem criou o arquivo (`rod`), não `www-data` — aconteceu com
`sistema_questoes` mesmo depois de já ter corrigido os outros três.

---

### 7.8 Healthz de verdade e rollback automático

O smoke-test aceitava qualquer 2xx/3xx. Em seis apps a `HEALTH_URL` era a
home, que redireciona para o login (302) — inclusive com o banco fora. E,
quando falhava, o script só **imprimia** o comando de rollback.

O esqueleto novo está em `examples/cd-deploy.sh` (testado em
`tests/test_cd_deploy.py`, contra um repositório git de mentira):

- **Só 200 conta.** Um `/healthz/` que redireciona é rota errada ou middleware
  de login na frente — é o que o smoke-test existe para pegar.
- **Rollback automático quando o deploy não trouxe migração:**
  `git reset --hard` para o commit anterior, `pip install` do lock antigo,
  `collectstatic`, `restart` (não `reload`: o pip pode ter trocado pacotes que
  o mestre do gunicorn carregou) e checa a saúde de novo. O CD fica vermelho
  do mesmo jeito: o deploy falhou, só não ficou no ar.
- **Com migração, não volta sozinho.** Código antigo contra schema novo é pior
  que o código novo quebrado. O script para, explica, e o caminho é o da
  seção 3.4 (backup pré-deploy).
- `exit $?` na mesma linha do bloco `flock`: o `git reset` do rollback
  reescreve o próprio script no disco enquanto o bash ainda está lendo.

O `/healthz/` vem de `examples/healthz.py`: toca banco, cache e (se houver)
broker do Celery, e responde 200 ou 503 com corpo neutro (o motivo vai para o
log). Fica fora de middlewares de login e de aceite de termos.

Situação em 05/11/2026: `sistema_arq`, `sistema_financas` e
`sistema_orcamentos` têm `/healthz/` (só retorna 200, sem tocar no banco);
`dojo` tem `/saude/` com banco. `divisor_pdf`, `dracma`, `sistema_questoes`,
`sistema_trilhas` e `sistema_vetorial` apontam para a home.

Adoção por app (um PR em cada):

1. copiar `examples/healthz.py` para `core/healthz.py` e ligar `healthz/` no
   `urls.py` (ou trocar a view existente por esta);
2. trocar o corpo do `deploy/cd-deploy.sh` pelo esqueleto, mantendo as
   variáveis do topo do app e `HEALTH_URL=https://APP.stolben.com/healthz/`;
3. conferir no sudoers do `deploy` (7.2) que o `restart` da unidade web
   existe — o rollback depende dele;
4. o primeiro deploy depois do merge ainda roda o script **antigo** (o
   `authorized_keys` chama o arquivo do checkout, que só é atualizado pelo
   próprio deploy). O novo vale a partir do segundo.

## 8. Ligar as etapas de qualidade (diff, frontend, layout)

As três nascem desligadas. A ordem abaixo é do menor para o maior atrito, e o
princípio é sempre o mesmo: **medir o passivo antes de bloquear**, uma etapa por
vez. Ligar as três de uma vez torna impossível atribuir ruído a causa — foi o
erro que a primeira versão deste plano cometia ao propor "rodar tudo sem
bloquear" no `sistema_trilhas`.

### 8.0 Testar um commit de trabalho antes de mover a `v1`

Para exercitar uma etapa nova num runner antes de a tag se mover, o chamador
precisa de **duas** mudanças, não uma:

```yaml
    uses: rigst/ci/.github/workflows/python-django.yml@<sha do commit de trabalho>
    with:
      ci-ref: "<o mesmo sha>"
```

Hoje o `ci-ref` não é mais necessário: o passo *Resolver o commit do rigst/ci*
lê o SHA do `uses:` no arquivo do chamador (README, seção `ci-ref`). O texto
abaixo é de quando ele era. Antes dessa correção, sem o `ci-ref`, o `uses:`
trazia o YAML novo e o `.ci-shared` trazia os scripts de outro commit. O job falha com `No such file or directory`, e a etapa de a11y
passa ao lado porque o `a11y.py` existe nos dois — o que aponta para o lugar
errado. A guarda "Conferir os scripts compartilhados" existe para dizer isso em
uma linha; leia a saída dela antes de investigar qualquer outra coisa.

As duas linhas saem juntas quando a `v1` se move.

**O `ci-ref` reprova o gate do Sonar enquanto o PR de teste estiver aberto.**
O valor é um SHA de 40 hexadecimais, e o detector de segredos o classifica
como token do SonarQube (`secrets:S6702`, BLOCKER). O `new_security_rating`
vai a 5 e derruba o `Quality Gate`, o que por sua vez reprova o job `CI`.
Medido em 12/09/2026 no `sistema_arq` e no `dojo` ao mesmo tempo — não é
coincidência nem repo específico.

Isso não invalida o teste: os jobs do pipeline rodam e reportam normalmente,
e é neles que se lê o resultado. Confira job a job em vez de olhar o
vermelho do topo:

```bash
gh pr checks <N> -R rigst/PROJETO
```

E não tente consertar o gate: o PR de teste é descartável e nasce marcado
para não ser mesclado.

### 8.1 `diff-quality` — comece por esta

É a de menor atrito da frota inteira: só olha as linhas que o PR adiciona, então
não enxerga nada do passivo herdado. Medição em 20 commits de cada projeto
(2026-09-10) deu de zero a cinco erros por projeto.

```yaml
      run-diff-quality: true
      diff-quality-fail-on: nenhum   # primeira rodada: só relatar
```

Abra um PR qualquer, leia o resumo no painel do job, e confira se algum achado
é falso positivo no seu projeto. Depois:

```yaml
      diff-quality-fail-on: erro
```

Não precisa de `soft-fail`: com `fail-on: nenhum` o job já sai com zero.

Quando um achado for legítimo, a saída é o comentário de supressão **com
motivo**, e não desligar a regra:

```python
# qualidade: ignorar excecao-engolida — integração opcional, o app sobe sem ela
```

Supressão sem motivo legível vira erro por si só (`supressao-sem-motivo`). Isso
é de propósito: a exceção fica no diff, e o revisor decide se aceita.

### 8.2 `frontend` — esta enxerga o passivo

Ao contrário da anterior, analisa o arquivo inteiro. Passivo medido na frota:
221 achados de Stylelint (129 só no `sistema_orcamentos`), 37 de djlint, 58
avisos de ESLint e **zero erros de ESLint**.

```yaml
      run-frontend: true
      frontend-paths: "static"       # nunca "." num projeto Django
      template-paths: "templates"
      frontend-fail-on: nenhum
      soft-fail: "frontend"          # some quando o fail-on apertar
```

Baixe o artefato `frontend` e olhe a tabela do resumo: ela já ordena os arquivos
por número de achados, que é a fila de trabalho. Como o que bloqueia (ESLint
severidade 2 e template estruturalmente quebrado) está em zero na frota, dá para
apertar rápido:

```yaml
      frontend-fail-on: erro
      soft-fail: ""
```

Se o projeto tem `.stylelintrc.json` ou `eslint.config.mjs` próprio, ele vence a
config compartilhada — mesma convenção do ruff.

### 8.3 `layout` — precisa de rotas declaradas

```yaml
      run-layout: true
      layout-fail-on: nenhum
      layout-paths: |
        /
        /entrar/
```

`layout-paths` vazio com o job ligado **falha dizendo isso**, igual ao a11y.
Rota autenticada precisa de semeadura:

```yaml
      layout-setup-command: python manage.py loaddata ci_layout
```

O relatório sai por combinação de página e largura. Leia os `erro` primeiro:
`overflow-horizontal` costuma ter uma causa única que explica os demais achados
da mesma página. Depois aperte para `layout-fail-on: erro`.

Site estático usa os mesmos inputs no `static-site.yml`, e `layout-paths` vazio
ali mede todo `*.html` do repositório.

### 8.3.1 Antes de investigar um achado: confira que a etapa olhou a página certa

Este passo veio de uma sessão inteira apertando os gates da frota, e é o que
mais tempo economiza.

**O log do servidor está no artefato.** `a11y/servidor.log` e
`layout/servidor-layout.log` trazem o status de cada requisição. Abra antes de
qualquer outra coisa quando o achado não bater com o código:

```bash
gh run download <run> --repo rigst/<projeto> --name layout --dir /tmp/x
grep -oE '" [0-9]{3} ' $(find /tmp/x -name 'servidor-layout.log') | sort | uniq -c
```

Só `200` e `302` valem. Qualquer `4xx` significa que a etapa mediu outra coisa.
Hoje o pipeline reprova essas rotas, mas a mensagem diz *que* falhou, e o log
diz *quais* e *quantas*.

**Três causas de 4xx já encontradas na frota, todas de configuração:**

| sintoma | causa | conserto |
|---|---|---|
| 400 em **todas** as rotas | `ALLOWED_HOSTS` de teste sem `127.0.0.1` | acrescentar no `test-env` |
| 404 em `/termos/` e `/privacidade/` | falta o `a11y-setup-command`/`layout-setup-command` que publica os documentos | declarar `importar_documentos_legais --publicar` |
| 404 numa rota só | a rota não existe **neste** projeto | tirar da lista; veio copiada de outro repo |

**Dois sinais que denunciam medição errada antes mesmo do log:**

- **Números idênticos entre projetos diferentes.** Três repositórios acusaram
  exatamente 5 `overflow-horizontal` e 15 `elemento-fora-da-viewport`. Era a
  mesma página de erro do Django nos três.
- **Seletores que não existem no código.** `table.meta` e `table.req` não
  aparecem em nenhum repositório da frota — são da tela de debug do Django.

### 8.3.2 Como ler um achado antes de consertar

**Achado repetido em N arquivos costuma ser UM componente.** Os 15 `H043` do
`sistema_arq` eram o mesmo botão de fechar modal. Achar o componente custa menos
que N inspeções — mas conferir os N antes de aplicar a mudança em massa não pode
ser pulado: se um deles fosse botão solto dentro de outro formulário,
`type="submit"` seria justamente o bug que a regra alerta.

**Achado às dezenas com o mesmo seletor costuma ser a regra errada, não o
código.** Sessenta `elemento-fora-da-viewport` no `site_stolben` eram brilho
decorativo recortado, gaveta fora da tela e tabela em contêiner rolável.
Discriminador barato: `elemento-fora-da-viewport` **sem** `overflow-horizontal`
na mesma página quase sempre é falso positivo — se nada empurra a página, o
usuário não vê nada.

**Número que não se move depois de uma mudança significa que a mudança não
tocou a causa** — não que falta mais uma tentativa. Três consertos de CSS
seguidos devolveram 752px, os três. Documentar a causa medida vale mais que um
quarto palpite.

### 8.3.2.1 Trate a lista de bloqueantes como checklist fechado

Ao apertar o `sistema_trilhas` eu corrigi o contraste e a página offline,
troquei o `fail-on` e o `frontend` reprovou — nos **dois `H043` que estavam na
medição original desde o começo**. A lista tinha sido lida horas antes, e os
dois sumiram de vista no meio dos outros achados.

Antes de trocar qualquer `fail-on`, releia o relatório e confira item por item.
Uma rodada de CI por esquecimento custa mais que a releitura:

```bash
gh run download <run> --repo rigst/<projeto> --name frontend --dir /tmp/fe
python3 -c "import json;[print(a['regra'],a['arquivo'],a['linha']) for a in json.load(open('/tmp/fe/frontend.json')) if a['severidade']=='erro']"
```

### 8.3.3 Consertos que se repetiram na frota

| achado | causa recorrente | conserto |
|---|---|---|
| `H043` | botão de fechar modal dentro de `<form method="dialog">` | `type="submit"`: o default já é esse, declarar explicita |
| `H025` | `<option>` sem tag de fechamento em `<datalist>` | fechar; é HTML válido sem, mas custa nada |
| `elemento-fora-da-viewport` numa tabela | item de grid não encolhe (`min-width: auto`), então a tabela empurra a página em vez de rolar no `.ds-table-wrap` | `min-width: 0` nos itens de grid |
| contraste `serious` em texto pequeno | tinta `--dim` (3.8:1) em texto abaixo de 18px | usar `--muted`, que passa folgado |

### 8.4 Ordem recomendada entre os projetos

Não é a ordem de tamanho, é a ordem de onde o problema está:

| # | projeto | por quê |
|---|---|---|
| 1 | `sistema_orcamentos` | pior CSS da frota: 5.712 linhas, `app-overrides.css`, 129 seletores duplicados |
| 2 | `sistema_trilhas` | maior base Python e melhor suíte — melhor lugar para calibrar o backend |
| 3 | `site_stolben` | valida o caminho sem Django, no `static-site.yml` |
| 4 | `divisor_pdf` | maior densidade de JS e 21 `except Exception` em 53 arquivos |
| 5 | `sistema_vetorial` | 21 `except Exception`, 2.104 linhas de JS |
| 6 | `sistema_questoes` | 19 `!important` |
| 7 | `sistema_arq` | 23 apps — melhor teste da duplicação entre camadas |
| 8 | `sistema_financas` | mais limpo nos indicadores; entra tarde |
| 9 | `dojo` | Python 3.13 e suíte visual já instável; entra por último |

### 8.5 Relatório mensal da frota

`relatorio-frota.yml` roda no dia 1 de cada mês no próprio `rigst/ci`. Exige o
secret `FROTA_TOKEN` (PAT de leitura sobre os repositórios da frota); sem ele o
workflow avisa e sai sem reprovar.

Para rodar sob demanda:

```bash
gh workflow run relatorio-frota.yml --repo rigst/ci
```

O relatório não bloqueia nada. Serve para duas perguntas que nenhum job de PR
responde: qual arquivo cruza tamanho, churn e proporção de commits de conserto
(a fila de refatoração), e quais funções existem idênticas em mais de um
repositório. Na primeira execução foram 47 funções duplicadas entre projetos,
concentradas em `legal/`, `scripts/licencas_terceiros.py` e
`deploy/nginx_acesso.py`.

A retenção do artefato é de 400 dias de propósito: o valor está na série
histórica. Comparar o relatório de janeiro com o de junho responde se a
duplicação cresceu — que é a pergunta que ele existe para responder.

## 9. Dependências: lock do Dependabot e auditoria agendada

### 9.1 Auditoria diária dos locks da main

`auditoria-dependencias.yml` roda todo dia às 9h UTC neste repositório. Para
cada app, baixa o `requirements.lock` da main (o que o CD instala) e roda o
`pip-audit` nele, sem instalar nada. Depois `scripts/auditar_locks.py`:

- tira a nota de cada achado do advisory do GitHub (a mesma régua do
  Dependabot; o pip-audit não dá severidade);
- mantém **uma issue por app** aqui, rótulo `auditoria-dependencias`, com a
  versão mínima que zera tudo; fecha sozinha quando o lock fica limpo;
- deixa o job vermelho com achado `high` ou pior (o GitHub manda e-mail);
- diz **qual PR resolve e por que está parado**: para cada pacote vulnerável,
  os PRs de pip abertos pelo Dependabot no app que sobem aquele pacote, se a
  versão nova corrige tudo, há quantos dias estão abertos, o CI (verde,
  vermelho com link de cada job que falhou, rodando) e os motivos do último
  comentário "Auto-merge de CVE: não". Pacote sem PR aparece como "corrigir à
  mão";
- põe no **topo** da issue (bloco `[!CAUTION]`) o PR que corrige CVE high ou
  critical e só não foi mergeado por transitiva de versão maior (9.5).

Em 12/2026 a issue só dizia `django>=6.1.4`, e o PR que fazia exatamente isso
ficou dias verde e parado em cinco apps por causa do `jiter` 0.18 → 0.19.
Erro ao consultar a API dos apps vira uma linha de aviso na issue; não derruba
a auditoria.

A lista de apps fica no próprio workflow (`APPS`). Para rodar sob demanda:

```bash
gh workflow run auditoria-dependencias.yml --repo rigst/ci
gh workflow run auditoria-dependencias.yml --repo rigst/ci -f fail-on=critical
```

Para ver o corpo das issues sem mexer nelas (só lê a API), com os JSON do
pip-audit numa pasta `auditoria/`:

```bash
python CLONE_DO_CI/scripts/auditar_locks.py --seco --resumo \
  --app dojo=auditoria/dojo.json --repo dojo=rigst/dojo
```

Isto não substitui a auditoria noturna dos venvs no servidor (seção 6): ela
olha o que está **instalado**; esta, o que **será** instalado no próximo deploy.

### 9.2 Lock regenerado no PR do Dependabot

O Dependabot atualiza `requirements.txt` e não sabe que o `requirements.lock`
existe. O job "lock com hashes" reprovava todo PR dele (99 entre 06/09 e
05/11/2026), e eles ficavam parados — inclusive os de segurança.

`lock-dependabot.yml` (reutilizável) roda no PR do Dependabot, regenera o lock
com `gerar_lock.py` e faz commit no branch do PR. O push usa uma **deploy key
com escrita**, não o `GITHUB_TOKEN`: commit feito com o token não dispara
workflow, e o CI nunca rodaria sobre o lock novo.

Uma vez por repositório:

```bash
APP=sistema_vetorial
ssh-keygen -t ed25519 -N "" -C "lock-dependabot@$APP" -f "/tmp/lock_$APP"
gh repo deploy-key add "/tmp/lock_$APP.pub" --repo "rigst/$APP" \
  --title "lock-dependabot" --allow-write
# secret do DEPENDABOT, não de Actions: workflow disparado pelo Dependabot
# só enxerga os secrets deste conjunto.
gh secret set LOCK_DEPLOY_KEY --app dependabot --repo "rigst/$APP" < "/tmp/lock_$APP"
shred -u "/tmp/lock_$APP" "/tmp/lock_$APP.pub"
```

Depois, copiar `examples/caller-lock-dependabot.yml` para
`.github/workflows/lock-dependabot.yml` do app, com o SHA do `rigst/ci` e a
versão de Python **de produção** (a do cabeçalho do `requirements.lock`; o
`sistema_arq` usa 3.14 e `--sdist-only ofxparse=beautifulsoup4,lxml,six`).

Rede: o `gerar_lock.py` tenta de novo erro transitório do PyPI (conexão, EOF
de SSL, timeout, HTTP 429/5xx) até 5 vezes, esperando 2/4/8/16 s, com timeout
de 30 s por requisição; a resolução do pip (`--retries 5 --timeout 30`) é
refeita inteira se a saída dele for de rede. Erro definitivo falha na hora:
404, versão sem artefato, conflito de resolução, versão que exige outro Python.
Antes disso, um único `SSL: UNEXPECTED_EOF_WHILE_READING` deixou o PR de CVE
do Django no dracma (#32) vermelho para sempre. Se o job `lock / regenerar
lock` ainda assim falhar, o log diz qual dos dois foi: rede → *Re-run failed
jobs*; definitivo (ex.: dracma #38, `django-unfold` 0.112 só para Python ≥ 3.13)
→ o bump não serve para o Python de produção.

O que esperar num PR do Dependabot: o CI roda e reprova no lock; em paralelo
este workflow empurra o commit do lock; o CI roda de novo e passa. O
`dependabot.yml` de cada app agrupa as atualizações (`groups:`), para vir um
PR por semana em vez de sete.

### 9.3 Pip-audit do lock no CI de cada PR

O passo `pip-audit` do job de segurança audita o que o pip resolve **hoje** a
partir do `requirements.txt` — transitivas na versão mais nova. O lock pode
estar congelado numa versão vulnerável e o CI passar: foi o caso do brotli
1.2.0 em três apps. Com `run-lock: true`, o job agora também audita o lock em
si (`pip-audit do lock`). Como o CD só roda depois do CI verde na main, esse
passo é o portão do deploy.

Transitiva vulnerável se corrige fixando a versão corrigida no
`requirements.txt` (com comentário dizendo de quem ela é transitiva) e
regenerando o lock. CVE sem versão corrigida: exceção com prazo (9.6).

### 9.4 Testes em PostgreSQL

Produção roda PostgreSQL 16 em todos os apps Django. Seis deles testavam em
SQLite (`postgres: false`): diferenças de collation, `ILIKE`, JSON,
constraints e transações só aparecem depois do deploy. O input `postgres`
(default `true`) sobe um `postgres:16` no runner para pytest, e2e, a11y e
layout.

Ligar num app: tirar `postgres: false` do `ci.yml` e apontar o banco de teste
para o container (`DB_ENGINE`/`DB_*` ou `DATABASE_URL`, conforme o settings
do app) no `test-env`. Os apps de settings divididos (`development.py` com
SQLite fixo) precisam de um `config/settings/test.py` que herde do
development e troque só o `DATABASES`, apontado por `test-settings-module`.

### 9.5 Merge automático de PR que só corrige CVE

O Dependabot abre o PR de segurança e o lock-dependabot regenera o lock; faltava
alguém apertar o botão. `automerge-dependabot.yml` (reutilizável, chamado pelo
app via `workflow_run` quando o CI do PR termina **verde**) roda
`scripts/automerge_dependabot.py`, que mergeia sozinho só se **todas** valerem:

1. PR do Dependabot em `dependabot/pip/...`, e o CI verde é do commit atual;
2. só `requirements.txt` e `requirements.lock` mudaram;
3. o pip-audit acha CVE no lock da main que o lock do PR não tem, e o lock do
   PR não traz CVE nova;
4. toda dependência direta que muda tinha CVE na main (o PR semanal agrupado,
   com outras atualizações, continua indo para revisão);
5. nada muda de versão maior, nem transitiva (`X.*` → `Y.*`; em `0.x` a minor
   conta), e nenhuma dependência direta entra ou sai.

Senão, ele comenta no PR o motivo e não mexe. Comentário ninguém lê; por isso,
quando o **único** motivo é transitiva de versão maior (regra 5) e o PR corrige
CVE high ou critical (nota do advisory do GitHub; sem nota conta como high), o
comentário começa com "CVE critical parada por causa de transitiva `jiter`
(0.18.0 → 0.19.0); revise e faça merge", explica o risco de esperar e o de
mergear, o log do job ganha um `::warning::` e a auditoria diária (9.1) põe o
PR no topo da issue do app. A regra em si **não afrouxa**: quem decide é
humano. Para esse caso: ler o changelog da transitiva, conferir que o CI
inteiro passou no commit e fazer o merge à mão. O merge usa
`--match-head-commit` (só o SHA auditado) e passa pela proteção da main, que
continua exigindo todos os checks. O código do PR nunca é executado aqui, só
lido com `git show`; o workflow roda com o da main (`workflow_run`).

Merge pelo `GITHUB_TOKEN` **não gera push**, então o script dispara o CI da main
(`workflow_dispatch`) depois; o CD segue se ele passar. O
`confere_main_producao.py` (6.3) pega se algo escapar. PR atrás da main: o
script atualiza o branch, dispara o CI nele e decide de novo quando terminar.

No app: copie `examples/caller-automerge-dependabot.yml` para
`.github/workflows/automerge-dependabot.yml`, com o `uses:` no mesmo SHA do
`ci.yml`. A ref do `.ci-shared` sai do próprio `uses:` (README, seção
`ci-ref`); no primeiro ensaio ela caiu na `v1`, que não tinha o script.
Não precisa de secret nem de review: a main não exige aprovação.
Simular sem mexer em nada: *Actions → Auto-merge de CVE → Run workflow* com o
branch do Dependabot e `seco` marcado.

Validado em casos reais: o bump do pypdf 6.20.1 → 6.21.4 do divisor_pdf (14
CVEs) seria mergeado; o PR semanal agrupado do trilhas (#52, com anthropic
0.x → 2.x, django-redis 6 → 7) vai para revisão. O dojo #70 (django
6.1.2 → 6.1.4, CVE critical) vai para revisão só pelo `jiter` 0.18 → 0.19, e é
o caso que o alerta acima descreve.

### 9.6 Exceção pontual de CVE sem correção

Para quando o pip-audit acusa uma CVE **sem versão corrigida publicada**, numa
parte do pacote que o app não usa. Caso que motivou: Pillow 13.0.0,
CVE-2026-137940 (`ImageMath`), 22/12/2026, sem nada mais novo no PyPI.
`soft-fail: pip-audit` não serve: desliga a auditoria inteira, inclusive para
a próxima CVE que importar.

No app, na raiz, versionado (um bloco por advisory):

```toml
# .pip-audit-excecoes.toml
[[excecao]]
id = "CVE-2026-137940"
pacote = "pillow"
motivo = "Falha no ImageMath, que o app não usa; sem versão corrigida no PyPI."
expira = 2027-01-21
```

Regras (`scripts/excecoes_pip_audit.py`, as mesmas no CI do PR e na
auditoria diária):

- `id`: `CVE-…`, `GHSA-…` ou `PYSEC-…`. Casa também com os aliases do achado
  (o pip-audit pode reportar o PYSEC ou o GHSA e não o CVE). Curinga não existe.
- `pacote`: precisa casar com o do achado; a mesma CVE em outro pacote conta.
- `motivo`: obrigatório. Diga por que o app não é afetado.
- `expira`: `AAAA-MM-DD` (com ou sem aspas), vale até o fim do dia, no
  **máximo 30 dias** depois de hoje. Vencida ou mais longe que isso reprova o
  job. Para renovar: nova data e motivo revisto (a correção saiu?).
- Achado coberto vira `::warning::` com motivo e dias restantes; o passo passa.
  A tabela do resumo do job lista as ignoradas numa seção própria.
- Exceção que não casou com achado em nenhum dos dois passos (ambiente e lock)
  gera aviso "pode remover". Remova assim que o pacote corrigido entrar.
- App sem o arquivo: nada muda.

Na auditoria diária (9.1), o arquivo é lido da main do app: achado coberto
aparece na issue como "ignorada até D: motivo" e não conta para o vermelho; a
issue fica aberta até o pacote ser corrigido. Vencida, o achado volta a contar
e a issue diz por quê.

Testar antes de commitar no app, com o JSON do pip-audit do lock:

```bash
pip-audit -r requirements.lock --require-hashes --disable-pip \
  --format json --output pip-audit-lock.json; codigo=$?
python CLONE_DO_CI/scripts/excecoes_pip_audit.py aplicar \
  --auditoria pip-audit-lock.json --rotulo lock --codigo-pip-audit "$codigo"
```

## 10. Cabeçalhos de segurança e varreduras do GitHub

### 10.1 Cabeçalhos conferidos na URL pública

`headers.yml` roda todo dia às 9h15 UTC e pede cada URL pública da frota sem
seguir redirecionamento (`scripts/conferir_headers.py`). Erro (job vermelho):
falta de HSTS (ou max-age < 6 meses), `X-Content-Type-Options: nosniff` ou
proteção contra frame. Aviso: falta de CSP, Referrer-Policy ou
Permissions-Policy, e CSP com `'unsafe-eval'`.

Os cabeçalhos vêm de dois lugares — middleware do Django e `add_header` do
nginx — e os testes de app só enxergam o primeiro. Lembrete do nginx:
`add_header` dentro de um `location` **substitui** todos os do `server`, não
soma; repita os cabeçalhos no `location` que tiver os seus.

Para conferir à mão:

```bash
python scripts/conferir_headers.py --fail-on aviso https://app.stolben.com/healthz/
```

### 10.2 Varreduras do GitHub (ligadas em 05/11/2026 nos 11 repos)

- **secret scanning + push protection**: o push com segredo conhecido é
  recusado no `git push`, antes de chegar ao histórico. Gratuito em repo
  público. O gitleaks do CI continua: ele pega padrões que o GitHub não
  conhece (ex.: chave de teste com formato de produção).
- **Dependabot alerts + security updates**: alerta de CVE e PR automático de
  correção, separado do PR semanal agrupado (`applies-to: version-updates`
  deixa os de segurança fora do grupo de propósito).
- **CodeQL (default setup)**: análise de Python, JavaScript e Actions em push
  e PR, configurada pelo próprio GitHub, sem workflow no repo. Alertas em
  *Security → Code scanning*. Começa informativo; não é check obrigatório.

### 10.3 `check --deploy` em WARNING

O padrão do pipeline é `django-check-fail-level: WARNING`. Os apps que baixavam
para ERROR (dojo e arq) deixavam passar HSTS incompleto (W005/W021). Aviso que
for decisão consciente se silencia no settings com `SILENCED_SYSTEM_CHECKS` e
um comentário dizendo por quê — nunca baixando o nível do job inteiro.

---

## 11. pre-commit: o ruff do CI antes do push

Ruff e Sonar são as falhas mais comuns em PR humano (auditoria de 05/11). O
ruff dá para pegar antes do push, com a **mesma versão e a mesma config** do
job `ruff`: este repo serve os hooks `ruff-ci` e `ruff-format-ci`
(`.pre-commit-hooks.yaml` → `scripts/pre_commit_ruff.py`).

No app, copie `examples/pre-commit-config.yaml` para `.pre-commit-config.yaml`
com o `rev` igual ao SHA do `uses:` do `ci.yml`, e em cada clone:

```bash
uv tool install pre-commit   # uma vez na máquina
pre-commit install           # uma vez por clone
```

- A versão do ruff é o `RUFF_VERSION` do `python-django.yml`;
  `tests/test_pre_commit_ruff.py` reprova se as duas divergirem.
- A config segue a regra do job: se o app tem `[tool.ruff]`, `ruff.toml` ou
  `.ruff.toml`, vale a dele; senão, `configs/ruff.toml` deste repo, lido do
  checkout que o próprio pre-commit faz no `rev`. Nada é copiado para o app.
- O ruff roda via `uvx ruff@VERSAO`, sem instalar nada no projeto.
- `check` corrige o que é automático (`--fix`) e reprova o resto; `format`
  reformata. Em ambos o commit para e os arquivos ficam alterados para revisar.
- Ao subir o pin do `rigst/ci` num app, suba o `rev` junto.

mypy fica de fora de propósito: ele precisa do venv do app com django-stubs, o
que deixa cada commit lento. O job do CI continua cobrindo.

