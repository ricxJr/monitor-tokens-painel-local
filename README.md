# Monitor de tokens · Claude Code (painel local)

Painel que lê o histórico de uso do Claude Code **no seu computador** e mostra:

- consumo estimado do bloco de 5 horas (e os limites reais do plano, se a status line estiver ligada);
- **tokens** por dia, horário, modelo, sessão e projeto, e **por que um dia gastou mais que outro** (sem skill, sob skill, subagentes, pausas, contexto grande);
- desperdício: regravação de cache, releituras, contexto injetado, sessões grandes paradas;
- peso de cada ferramenta/MCP no contexto;
- consumo por skill e por subagente;
- numa aba à parte (**US$ e dados**), o mesmo consumo valorado em dólar/real e a conferência dos preços contra o custo que o próprio Claude Code registra.

> **A medida do painel é token.** Dólar e real aparecem só na aba "US$ e dados", como equivalente na tabela da API (tokens × preço): não é o que o plano cobra nem como o plano conta o limite.

### O que contar: "Todos os tokens" ou "Sem cache lido"

O seletor no topo vale para o painel inteiro. Cerca de 98% dos tokens são **leitura de cache** (o contexto relido a cada resposta), então:

- **Todos os tokens**: entrada + saída + cache lido + cache gravado, como o Claude Code registra. Acompanha o tamanho do contexto.
- **Sem cache lido**: só o trabalho novo (entrada, saída, gravação de cache). Mostra melhor o que você produziu e o efeito de pausas e sessões novas.

### Por que um dia gastou mais (aba Dias)

Cada resposta é classificada em uma origem exclusiva: **sob skill** (o Claude Code marcou uma skill ativa), **subagente** ou **conversa sem skill**. A aba Dias mostra:

- o gráfico de tokens por dia empilhado por skill (cinza = sem skill), com clique para abrir o dia;
- a tabela dia a dia: variação sobre a média, tokens por resposta (separa "conversei mais" de "cada resposta ficou mais pesada"), % sob skill, skill principal, subagentes, regravação de cache e respostas com contexto acima de 400 mil;
- o detalhe do dia, com frases de diagnóstico geradas dos números;
- **Comparar dois dias**: a diferença é dividida exatamente entre conversa sem skill, cada skill e subagentes.

A aba **Skills e agentes** compara tokens por resposta sob skill × sem skill, por skill e por sessão. É correlação, não causa: skills costumam ser usadas em trabalho mais longo.


### A tela

- **Oito telas**, no menu lateral (monitor deitado/paisagem) ou nas abas do topo (monitor em pé/vertical ou janela estreita): Visão geral, Dias, Skills e agentes, Desperdício, Contexto, Sessões, Ferramentas, US$ e dados.
- **No topo**: período (24 h, 7, 30, 90 dias, tudo; 7, 30 e 90 dias são dias inteiros do calendário contando hoje, e 24 h são as últimas 24 horas), moeda (US$ ou R$ pela PTAX), Exportar, Ajustes (assento e cota do bloco) e tema claro/escuro. As escolhas ficam salvas no navegador.
- **Explicações** ficam no ícone ⓘ ao lado de cada título: passe o mouse (ou use Tab) para ler.
- **Sessões**: clique numa linha (em qualquer tela) para abrir o detalhe com a curva de contexto. `Esc` fecha.
- A tela se atualiza sozinha a cada 10 s, mas só redesenha quando você não está mexendo nela. Com a janela minimizada (ou a aba do navegador escondida) ela não pede dados ao servidor, e atualiza ao voltar.

## Como usar

### Opção 1: o aplicativo (não precisa de Python)

**Primeira vez (instalação manual):**

1. Baixe o `monitor-tokens.exe` da [última release](https://github.com/ricxJr/monitor-tokens-painel-local/releases/latest) (e o `statusline-captura.exe`, se for usar os limites do plano).
2. Ponha numa pasta só dele, por exemplo `C:\Users\<você>\AppData\Local\Programs\Monitor de tokens`: o programa guarda os dados ao lado de si (veja a tabela abaixo). Se quiser, crie um atalho na área de trabalho ou fixe no menu Iniciar.
3. Dê dois cliques. O painel abre numa janela própria: sem terminal e sem navegador. A primeira leitura leva de alguns segundos a ~1 minuto; as seguintes usam cache e são rápidas.

Fechar a janela encerra tudo. Abrir de novo com ele já aberto só traz a janela para a frente.

> O `.exe` não é assinado: na primeira vez, o SmartScreen pode alertar. Em "Mais informações" use "Executar assim mesmo". As atualizações seguintes não passam por isso.

**Atualizações (automáticas, com um clique):** ao abrir, o app consulta a última release no GitHub. Se ela tiver uma versão diferente da sua, aparece no topo a faixa **Nova versão disponível** com o botão **Atualizar agora**: ele baixa o executável novo, confere (tamanho e sha256), troca o atual e reabre o app já na versão nova, com as mesmas escolhas de tela. O `statusline-captura.exe` que estiver na mesma pasta é atualizado junto. Para consultar de novo sem fechar o app, use **Verificar atualização**, no pé do menu, onde fica também a versão instalada. Fora isso, o app não consulta nada.

Os arquivos do usuário ficam **ao lado do `.exe`**, então leve a pasta toda se mudar de lugar:

| Arquivo | Para quê |
|---|---|
| `.cache/` | histórico já lido, cotação do dólar, limites capturados, porta do painel (`app.json`) e log (`monitor-tokens.log`) |
| `pricing.json` | tabela de preços; criado na primeira execução e editável |
| `pastas.txt` | pastas de histórico de outras máquinas (opcional) |

O `pricing.json` acompanha as atualizações enquanto você não o editar. Se você o editou, ele fica como está: para pegar a tabela nova, apague o arquivo e abra de novo.

Sem o Microsoft Edge WebView2 (já vem no Windows 10 e 11), o painel abre no navegador padrão e o programa se encerra sozinho uns minutos depois que a aba é fechada. Se algo der errado, o detalhe fica em `.cache/monitor-tokens.log`.

### Opção 2: pelo Python

1. Tenha o Python 3 instalado (<https://www.python.org/downloads/>).
2. Dê dois cliques em `iniciar.bat`: o painel abre no navegador, em <http://127.0.0.1:8765/>. Aceita `iniciar.bat --port 8766` e `iniciar.bat --no-browser`. Para fechar, feche a janela preta ou use `Ctrl+C`.

Assim não há atualização automática: atualize pelo Git. Para ver a janela do app sem gerar o `.exe`: `pip install -r requirements-build.txt` e `python app.py`.

O servidor só aceita acesso por `127.0.0.1` ou `localhost` (outro nome de host recebe erro 403).

### Publicar uma versão

1. No GitHub, crie uma release com a tag da versão (ex.: `v0.2.0`) e publique.
2. O workflow **Executável da release** (`.github/workflows/release.yml`) gera os dois executáveis com essa versão, testa o `monitor-tokens.exe` e anexa os dois à release. Leva alguns minutos.
3. Assim que o `monitor-tokens.exe` aparece na release, quem abrir o app (ou clicar em "Verificar atualização") recebe a oferta. Antes disso, o app mostra "em preparo".

Vale qualquer versão **diferente** da instalada, inclusive para voltar atrás: marque uma release antiga como "Latest". Rascunhos e pré-releases são ignorados. Se o workflow falhar, corrija e rode de novo em Actions → "Executável da release" → "Run workflow", informando a tag. O repositório precisa ser público para o app enxergar as releases sem login.

### Gerar o executável localmente

Execute `gerar-exe.bat` (ou `gerar-exe.bat 0.2.0` para gravar uma versão). Precisa do Python 3; as dependências de `requirements-build.txt` (PyInstaller e pywebview) são instaladas se faltarem. O CI usa o mesmo `build.py`. Gera em `dist/`:

- `monitor-tokens.exe`: o app (janela própria, sem console);
- `statusline-captura.exe`: a captura dos limites do plano (veja abaixo).

Sem versão, o `.exe` sai como "dev" e não se atualiza sozinho. O `index.html`, o `pricing.json` de origem, a pasta `vendor/` (biblioteca de gráficos) e a versão vão embutidos no `.exe`. As pastas `dist/` e `build/` não vão para o Git.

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

- **Cota do bloco**: um valor **seu**, em milhões de tokens, na contagem escolhida no topo. Sem ele não há percentual nem linha de limite.
- **Assento US$/mês**: quanto você paga; só usado na aba "US$ e dados".

## Preços (só para a aba US$ e dados)

`pricing.json` (US$ por milhão de tokens), conferido em 2026-12-08 com a página oficial de preços.

- O Haiku 5.5 tem tarifa por faixa: prompt acima de 100 mil tokens paga 5× em tudo (campo `tiers`).
- Modelo que não está no `pricing.json` **não é cobrado** em dinheiro: o aviso vermelho aparece na aba "US$ e dados" e o custo dele fica de fora dos totais em dinheiro (nunca usa o preço de outro modelo). Os **tokens** dele são contados normalmente.
- A aba "US$ e dados" compara o custo calculado com o registrado pelo Claude Code, sessão a sessão. É só relatório: o painel não sugere nem grava preço.

## Histórico de várias máquinas e retenção

- O Claude Code apaga transcritos com mais de 30 dias por padrão (`cleanupPeriodDays`). O painel guarda o que já leu em `.cache` e **não** apaga o histórico quando o arquivo some do disco (aparece como "arquivado" na aba US$ e dados > Sobre os dados). Para guardar mais tempo sem depender do cache, aumente `cleanupPeriodDays`.
- Para somar o histórico de **outras** máquinas, liste as pastas em `pastas.txt` (`Nome=Caminho`). As somas juntam tudo; a mesma resposta lida duas vezes é contada uma só.

## Enviar o resumo

Clique em "Exportar" (no topo), escolhendo antes o período (padrão 30 dias). Baixa um arquivo `monitor-tokens-resumo-AAAA-MM-DD-30d.json` **anonimizado**: só números, sem títulos de sessão, projetos, caminhos, ids, conteúdo de mensagens, nomes de skill, de hook e de servidor MCP (os MCP saem como "MCP #1, #2…"). Datas saem só como dia (`AAAA-MM-DD`, no fuso desta máquina), sem horário, inclusive o momento da exportação. Subagentes personalizados saem como "(personalizado #n)". Leva só o período escolhido: ficam de fora o bloco de 5 h em andamento, as sessões paradas e os valores em dinheiro da conferência de preço, que somam o histórico todo. Ficam nomes de modelo, de ferramenta nativa e de subagente nativo. Revise o arquivo antes de enviar a quem pediu.

## Privacidade

- Tudo roda e fica na sua máquina. O servidor escuta só em `127.0.0.1`; nada do seu uso é enviado a lugar nenhum. Chamadas de rede: a cotação do dólar no Banco Central e, só no app (ao abrir e em "Verificar atualização"), a consulta da última release no GitHub e o download do executável novo. Essas chamadas não levam nenhum dado seu. A biblioteca de gráficos ([Apache ECharts](https://echarts.apache.org/) 5.6.0, licença Apache 2.0, em `vendor/`) é servida pelo próprio painel, sem CDN.
- O painel mostra títulos de sessões e nomes de projetos, então não compartilhe prints sem revisar.
- O cache fica na pasta `.cache` ao lado do programa; apague-a quando quiser (o histórico que só existe nele, de transcritos já apagados do disco, se perde).

## Limites do método

- Lê o formato interno dos transcritos do Claude Code (não documentado). Se uma versão nova mudar o formato, o painel pode mostrar menos do que deveria; confira a conferência sessão a sessão na aba US$ e dados.
- Só enxerga esta máquina (mais as pastas de `pastas.txt`) e só o Claude Code: uso em outros dispositivos ou no claude.ai conta para o limite do plano e não aparece aqui.
- O "peso no contexto" por ferramenta (tokens do resultado + o quanto foram relidos) é uma estimativa (3,6 caracteres por token), não uma medição.
- Se a pasta de histórico for outra, defina `CLAUDE_PROJECTS_DIR=C:\caminho\projects` antes de iniciar (no `cmd`: `set CLAUDE_PROJECTS_DIR=...`).
