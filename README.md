# Monitor de tokens · Claude Code (painel local)

Painel que lê o histórico de uso do Claude Code **no seu computador** e mostra:

- consumo estimado do bloco de 5 horas (e os limites reais do plano, se a status line estiver ligada);
- custo e tokens por dia, horário, modelo, sessão e projeto;
- desperdício: regravação de cache, releituras, contexto injetado, sessões grandes paradas;
- peso de cada ferramenta/MCP no contexto;
- consumo por skill e por subagente;
- conferência dos preços contra o custo que o próprio Claude Code registra.

> Os valores em US$ são o **equivalente na tabela da API** (tokens × preço). Não é o que o plano cobra e não é como o plano conta o limite.

### A tela

- **Sete telas**, no menu lateral (monitor deitado/paisagem) ou nas abas do topo (monitor em pé/vertical ou janela estreita): Visão geral, Desperdício, Contexto, Sessões, Ferramentas, Skills e agentes, Preços.
- **No topo**: período (24 h, 7, 30, 90 dias, tudo), moeda (US$ ou R$ pela PTAX), Exportar, Ajustes (assento e cota do bloco) e tema claro/escuro. As escolhas ficam salvas no navegador.
- **Explicações** ficam no ícone ⓘ ao lado de cada título: passe o mouse (ou use Tab) para ler.
- **Sessões**: clique numa linha (em qualquer tela) para abrir o detalhe com a curva de contexto. `Esc` fecha.
- A tela se atualiza sozinha a cada 10 s, mas só redesenha quando você não está mexendo nela.

## Como usar

### Opção 1: executável (não precisa de Python)

1. Dê dois cliques em `monitor-tokens.exe`. O navegador abre em <http://127.0.0.1:8765/>.
   A primeira leitura leva de alguns segundos a ~1 minuto; as seguintes usam cache e são rápidas.
2. Para fechar, feche a janela preta ou use `Ctrl+C`.

Outra porta: `monitor-tokens.exe --port 8766`. Sem abrir o navegador: `monitor-tokens.exe --no-browser`.

Os arquivos do usuário ficam **ao lado do `.exe`**, então leve a pasta toda se mudar de lugar:

| Arquivo | Para quê |
|---|---|
| `.cache/` | histórico já lido, cotação do dólar e limites capturados |
| `pricing.json` | tabela de preços; criado na primeira execução e editável |
| `pastas.txt` | pastas de histórico de outras máquinas (opcional) |

> O `.exe` não é assinado: o SmartScreen ou o antivírus podem alertar. Em "Mais informações" use "Executar assim mesmo".
>
> Ao trocar por um `.exe` novo, o `pricing.json` que já existe ao lado dele **não é sobrescrito**. Para pegar a tabela de preços nova, apague esse arquivo (ou copie as linhas novas) e abra de novo.

### Opção 2: pelo Python

1. Tenha o Python 3 instalado (<https://www.python.org/downloads/>).
2. Dê dois cliques em `iniciar.bat`. Aceita as mesmas opções: `iniciar.bat --port 8766`, `iniciar.bat --no-browser`.

O servidor só aceita acesso por `127.0.0.1` ou `localhost` (outro nome de host recebe erro 403).

### Gerar o executável

Execute `gerar-exe.bat`. Precisa do Python 3; o PyInstaller é instalado se faltar. Gera em `dist/`:

- `monitor-tokens.exe`: o painel;
- `statusline-captura.exe`: a captura dos limites do plano (veja abaixo).

O `index.html`, o `pricing.json` de origem e a pasta `vendor/` (biblioteca de gráficos) vão embutidos no `.exe`. Depois de mudar `server.py` ou `index.html`, gere de novo. As pastas `dist/` e `build/` não vão para o Git.

## Limites do plano (5 horas e semanal)

Os logs **não** trazem o limite do plano, e o painel **não** o estima. Quem informa é o próprio Claude Code, no JSON da status line (campo `rate_limits`: `five_hour` e `seven_day`, para assinantes Pro/Max/Ultra). Para Team/Enterprise a documentação não confirma, e o `/usage` do Claude Code é a fonte.

Para o painel mostrar esse percentual, configure o `statusLine` no `settings.json` do Claude Code (use `/` nos caminhos):

```json
"statusLine": {"type": "command", "command": "C:/caminho/statusline-captura.exe"}
```

Sem o `.exe`, aponte para o script: `python C:/caminho/monitor-tokens/statusline-captura.py`.
Se você já tem uma status line, repasse o comando dela: `statusline-captura.exe --then "comando-da-sua-status-line"`.

O programa grava só os percentuais e horários de reinício em `.cache/rate_limits.json`, na mesma pasta do `monitor-tokens.exe`. Sem ele, o card "Bloco de 5 horas agora" mostra "Limite oficial do plano: não configurado"; com ele, a Visão geral ganha o quadro "Limites do plano".

Dois campos em **Ajustes** (botão ao lado de Exportar) são opcionais e vêm vazios, porque o painel não sabe esses valores:

- **Cota do bloco**: um valor **seu** em US$ equivalente. Sem ele não há percentual nem linha de limite.
- **Assento US$/mês**: quanto você paga. Sem ele não há comparativo com o assento.

## Preços

`pricing.json` (US$ por milhão de tokens), conferido em 2026-12-08 com a página oficial de preços.

- O Haiku 5.5 tem tarifa por faixa: prompt acima de 100 mil tokens paga 5× em tudo (campo `tiers`).
- Modelo que não está no `pricing.json` **não é cobrado** no painel: aparece um aviso vermelho no topo e o custo dele fica de fora dos totais (nunca usa o preço de outro modelo). Adicione o preço para incluir.
- A aba Preços compara o custo calculado com o registrado pelo Claude Code, sessão a sessão. É só relatório: o painel não sugere nem grava preço.

## Histórico de várias máquinas e retenção

- O Claude Code apaga transcritos com mais de 30 dias por padrão (`cleanupPeriodDays`). O painel guarda o que já leu em `.cache` e **não** apaga o histórico quando o arquivo some do disco (aparece como "arquivado" na aba Preços > Sobre os dados). Para guardar mais tempo sem depender do cache, aumente `cleanupPeriodDays`.
- Para somar o histórico de **outras** máquinas, liste as pastas em `pastas.txt` (`Nome=Caminho`). As somas juntam tudo; a mesma resposta lida duas vezes é contada uma só.

## Enviar o resumo

Clique em "Exportar" (no topo), escolhendo antes o período (padrão 30 dias). Baixa um arquivo `monitor-tokens-resumo-AAAA-MM-DD-30d.json` **anonimizado**: só números, sem títulos de sessão, projetos, caminhos, ids, conteúdo de mensagens, nomes de skill, de hook e de servidor MCP (os MCP saem como "MCP #1, #2…"). As datas são arredondadas para o dia (UTC), sem horário. Ficam nomes de modelo, de ferramenta nativa e de subagente nativo. Revise o arquivo antes de enviar a quem pediu.

## Privacidade

- Tudo roda e fica na sua máquina. O servidor escuta só em `127.0.0.1`; nada é enviado a lugar nenhum (única chamada de rede: cotação do dólar no Banco Central). A biblioteca de gráficos ([Apache ECharts](https://echarts.apache.org/) 5.6.0, licença Apache 2.0, em `vendor/`) é servida pelo próprio painel, sem CDN.
- O painel mostra títulos de sessões e nomes de projetos, então não compartilhe prints sem revisar.
- O cache fica na pasta `.cache` ao lado do programa; apague-a quando quiser (o histórico que só existe nele, de transcritos já apagados do disco, se perde).

## Limites do método

- Lê o formato interno dos transcritos do Claude Code (não documentado). Se uma versão nova mudar o formato, o painel pode mostrar menos do que deveria; confira a conferência sessão a sessão na aba Preços.
- Só enxerga esta máquina (mais as pastas de `pastas.txt`) e só o Claude Code: uso em outros dispositivos ou no claude.ai conta para o limite do plano e não aparece aqui.
- O "custo no contexto" por ferramenta é uma estimativa (3,6 caracteres por token), não uma medição.
- Se a pasta de histórico for outra, defina `CLAUDE_PROJECTS_DIR=C:\caminho\projects` antes de iniciar (no `cmd`: `set CLAUDE_PROJECTS_DIR=...`).
