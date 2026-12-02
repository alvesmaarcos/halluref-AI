# ALUC (halluref-AI) — Agente de IA para Auditoria e Detecção de Alucinações Bibliográficas

O ALUC extrai a bibliografia de arquivos PDF, BibTeX e LaTeX, compara as citações com registros bibliográficos e gera um relatório com as evidências de cada veredito. A análise é feita sobre os metadados das referências, como DOI, título, autoria e ano.

## Funcionalidades Principais

- **OCR local no Windows:** PDFs digitalizados podem ser lidos pelo reconhecimento de texto do Windows usando um idioma de OCR instalado no perfil.
- **Extração local:** Identifica a bibliografia em PDF e LaTeX e interpreta BibTeX diretamente. Se necessário, usa uma chamada opcional ao Gemini para estruturar um bloco bibliográfico identificado.
- **Auditoria em Python:** Resolve DOIs via Crossref, doi.org, DataCite e OpenAlex. Quando precisa buscar por título, consulta Crossref, OpenAlex e Semantic Scholar em cascata. Uma matriz de decisão classifica cada referência a partir dos metadados encontrados.
- **Investigação em lote:** Após a extração, o Gemini pode planejar buscas e selecionar registros em lotes de até dez referências elegíveis. Cada lote usa até duas chamadas. O Python confere os metadados antes de aceitar uma correção. As contagens de chamadas aparecem no relatório.
- **Vereditos:** Uma referência pode ser válida, suspeita, alucinada ou inconclusiva. Um DOI não localizado pede revisão do identificador. Evidência insuficiente pode deixar o resultado inconclusivo.
- **Exportação Multi-Formato (RF06):** Relatórios detalhados em **Markdown (`.md`)**, **JSON (`.json`)** e **PDF (`.pdf`)**.

## Como executar

Os comandos abaixo usam PowerShell. O projeto requer Python 3.10 ou superior. A leitura e a estruturação local funcionam sem chave do Gemini. As consultas às bases bibliográficas exigem acesso à rede.

### 1. Configurar ambiente virtual
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

### 2. Configurar variáveis de ambiente

Copie `.env.example` para `.env` e preencha `GEMINI_API_KEY` com a chave do Google AI Studio (opcional: a auditoria em Python também funciona sem ela).

```powershell
Copy-Item .env.example .env
```

| Variável | Uso |
| --- | --- |
| `GEMINI_API_KEY` | Ativa a extração assistida e a investigação em lote. `GOOGLE_API_KEY` é uma alternativa. |
| `ALUC_GEMINI_PARSER_MODEL` | Modelo para separar campos bibliográficos. Padrão `gemini-3.5-flash-lite`. |
| `ALUC_GEMINI_MODEL` | Modelo para planejar buscas e selecionar candidatos na investigação. Padrão `gemini-3.8-flash`. Na interface Web, a seleção da barra lateral define o modelo dessa execução. |
| `SEMANTIC_SCHOLAR_API_KEY` | Recomendada (gratuita, solicitada em https://www.semanticscholar.org/product/api#api-key). Sem ela, o Semantic Scholar responde HTTP 429 com frequência e as referências afetadas ficam como consulta incompleta. Respostas 429 são repetidas automaticamente até duas vezes. |

Os limites de requisições variam por projeto e modelo. O relatório conta as tentativas de extração e investigação separadamente. [Limites no Google AI Studio](https://aistudio.google.com/rate-limit)

### 3. Executar Interface Web (Streamlit)
```powershell
.\.venv\Scripts\streamlit run app.py
```

### 4. Executar via Linha de Comando (CLI)
```powershell
.\.venv\Scripts\python cli.py audit tests/fixtures/sample_references.bib --output-dir ./reports --format all
```

### 5. Executar Testes Automatizados
```powershell
.\.venv\Scripts\pytest tests/ -v
```

## Fluxo técnico passo a passo

```mermaid
flowchart TD
    A["CLI ou Streamlit"] --> B["1–2. Abrir o arquivo e isolar a bibliografia"]
    B --> C["3. Extrair os campos de cada referência"]
    C -.-> G["Validar estruturação assistida pelo Gemini"]
    G --> D
    C --> D["4. Resolver DOIs e buscar candidatos"]
    D --> E["5. Calcular métricas e aplicar a matriz de decisão"]
    E --> F["7. Consolidar e exportar o relatório"]
    E -.-> H["6. Investigar pendências em lote"]
    H --> F
```

### 1. Iniciar uma auditoria

A CLI e o Streamlit chamam `BibliographicAuditorAgent.audit_file(path, progress_callback)`. O método recebe o caminho do arquivo, registra as etapas no callback de progresso e devolve um `AuditReport`. [Orquestrador](src/aluc/agent/auditor_agent.py)

- **CLI.** O comando `audit` verifica se o caminho existe e mostra o progresso no terminal. [Implementação da CLI](cli.py)
- **Web.** O usuário envia um arquivo ou carrega a bibliografia de demonstração e clica em **Executar Auditoria Bibliográfica**. O Streamlit grava o upload em uma pasta temporária do servidor da aplicação e remove a pasta ao final da leitura e auditoria. [Implementação da interface](app.py)

### 2. Isolar a bibliografia

O módulo de [ingestão](src/aluc/ingestion/__init__.py) escolhe o extrator pela extensão e devolve o formato e o texto bibliográfico. Uma extensão desconhecida interrompe a execução.

| Entrada | Como o extrator encontra as referências |
| --- | --- |
| BibTeX (`.bib`) | O arquivo já contém a bibliografia. O leitor usa as entradas BibTeX como fonte dos campos da citação. |
| LaTeX (`.tex`) | Procura, nesta ordem, o ambiente `thebibliography`, um `.bib` embutido em `filecontents`, comandos `\bibitem` e um capítulo ou seção de referências. Se o documento apenas aponta para uma bibliografia externa, forneça o próprio `.bib`. |
| PDF (`.pdf`) | O pypdf extrai o texto das páginas. O extrator procura um cabeçalho de bibliografia ou uma sequência de referências numeradas. Quando necessário, repete a leitura preservando o layout. Se a seção continuar ausente e houver páginas sem texto, tenta OCR local do Windows, limpa ruídos do visualizador e normaliza marcadores numéricos. O OCR depende de um idioma de reconhecimento instalado. |

Se a extração devolver um bloco vazio, o relatório registra um aviso e zero referências analisadas. A prévia contém até os primeiros 1.500 caracteres do bloco, com indicação de truncamento quando aplicável.

### 3. Transformar o texto em referências estruturadas

Cada item vira um `ParsedReference` com texto original, título, autores, ano, veículo de publicação, DOI, URL e tipo inferido. No BibTeX, o leitor limpa a marcação LaTeX, separa autores pelo delimitador `and` e procura o veículo em campos como `journal`, `booktitle` e `publisher`. Em texto livre, o parser reconhece BibTeX embutido ou separa itens por `\bibitem`, numeração ou parágrafos. Posição do ano, aspas e pontuação ajudam a identificar os campos.

1. **Avaliar a extração local.** Para texto livre, o parser procura títulos muito curtos, autores ausentes e campos que parecem ter sido misturados, como DOI dentro do título ou URL no lugar do veículo. Também sinaliza títulos que parecem trechos da lista de autores (por exemplo, `A.; SOUZA, M`) e autores incompletos ou agrupados. O separador local não quebra a referência nas iniciais dos nomes, o que cobre os formatos ABNT, IEEE, Vancouver e APA. Em PDF, quando a sequência de marcadores permite estimar a quantidade de entradas, o parser também compara essa contagem com os itens extraídos.
2. **Pedir estruturação assistida quando necessário.** Com chave disponível, o parser usa até uma chamada da Interactions API e solicita JSON com esquema explícito. Quando a segmentação é aproveitável, envia em lote apenas as entradas incertas. Quando precisa recuperar a segmentação, envia a bibliografia isolada. A extração de um arquivo `.bib` é sempre local.
3. **Validar antes de aproveitar a resposta.** O Python confere os tipos com Pydantic e verifica a ordem, a cobertura e a correspondência dos campos retornados com os trechos originais. Em uma revisão parcial, só substitui os itens aprovados. Se a API falhar ou a resposta for insuficiente, a versão local continua disponível. [Implementação do parser](src/aluc/agent/parser_agent.py)

### 4. Consultar os registros bibliográficos

O auditor percorre as referências na ordem de extração. Cada item tem seu próprio histórico de consultas e seu melhor candidato.

1. **Resolver o DOI citado.** O auditor consulta primeiro o Crossref. Se faltar o registro, consulta o Handle em doi.org. Se o Handle confirmar o registro, tenta recuperar os metadados no DataCite e depois no OpenAlex, exigindo o mesmo DOI nessas duas consultas. O estado `INEXISTENTE_404` exige que o Crossref retorne 404 e que o Handle também indique ausência. Timeouts e indisponibilidade ficam registrados como falhas de consulta. [Resolução de DOI](src/aluc/clients/crossref.py)
2. **Buscar pelo título.** Se houver título e faltar confirmação suficiente, a ordem é Crossref → OpenAlex → Semantic Scholar. Cada requisição de busca inicial pede até cinco resultados. No Crossref, havendo o sobrenome do primeiro autor, outra consulta combina título e sobrenome. Se a busca continuar inconclusiva e o título extraído tiver até três palavras com um veículo de quatro ou mais palavras, o auditor também experimenta a combinação dos dois campos no Crossref. A cascata pode parar com título forte, autoria alta, ano aceitável e DOI resolvido quando informado. Um empate entre DOIs distintos faz a cascata prosseguir. [Cascata de consultas](src/aluc/agent/auditor_agent.py)
3. **Filtrar candidatos.** Os clientes convertem as respostas em `OfficialWorkMetadata`. Na busca textual, o auditor descarta candidatos de similaridade baixa ou sem correspondência de autoria. Uma similaridade parcial exige autoria alta e ano aceitável. O filtro rejeita conflitos de ISBN quando ambos estão disponíveis, certos tipos incompatíveis com um livro e preprints quando o veículo citado indica um periódico ou uma conferência. Para livros sem ISBNs comparáveis, uma diferença de ano superior a dois anos também exclui o candidato. [Filtros de publicação](src/aluc/rules/metrics.py#L322)
4. **Ordenar e escolher.** A comparação considera, em ordem, a faixa de título, o grau de autoria, a resolução do DOI, a tolerância de ano, a coincidência do veículo normalizado, a pontuação de título e a proximidade do ano. O registro do DOI citado tem prioridade sobre outro DOI quando o título tem pelo menos correspondência parcial, a autoria é alta e o ano é compatível. Se os candidatos mais bem classificados empatarem com DOIs distintos, o relatório registra os identificadores e deixa a correspondência em aberto. [Seleção e registro de evidências](src/aluc/agent/tools.py)
5. **Registrar a consulta.** O rastro guarda a operação, seus argumentos, o resumo e a quantidade de candidatos. O cliente usa `httpx`, timeout padrão de 15 segundos e intervalo mínimo entre chamadas ao mesmo host de 0,25 segundo para Crossref, doi.org, DataCite e OpenAlex, e de 1 segundo para Semantic Scholar. A auditoria prossegue com os dados disponíveis quando uma consulta falha. [Cliente HTTP](src/aluc/clients/http_client.py)

### 5. Medir a correspondência e emitir o veredito

| Evidência | Como é calculada |
| --- | --- |
| **Título** | Remove acentos e pontuação, converte para minúsculas e reduz espaços. O RapidFuzz calcula similaridade na ordem original (`ratio`) e com palavras ordenadas (`token_sort_ratio`). Vale a maior pontuação. **Forte** começa em 85%, **parcial** vai de 60% a menos de 85%, e **baixa** fica abaixo de 60%. Se a comparação inicial ficar abaixo de 85%, a junção de título e veículo pode substituir a pontuação quando atinge 90% e o título oficial termina com o trecho normalizado do veículo, de pelo menos duas palavras. |
| **Autoria** | Compara sobrenomes normalizados, trata sufixos como “Filho” e tolera pequenas variações em nomes longos. A correspondência é **alta** quando o sobrenome do primeiro autor coincide e a cobertura dos demais atinge 50%. A abreviação “et al.” indica omissão legítima de coautores. Com algum sobrenome em comum e evidência abaixo desse critério, a autoria fica **parcial**. |
| **Ano** | Usa a diferença absoluta entre o ano citado e o ano do registro. Até dois anos é aceitável. Quando um dos anos está ausente, a comparação fica indeterminada. |
| **DOI** | Compara o identificador citado com o do registro e avalia também se o título recuperado corresponde à referência. O estado do DOI e o veredito da referência aparecem em campos distintos. |
| **Escopo** | Identifica fontes de cobertura limitada, como normas, legislação, páginas web, teses, relatórios técnicos e livros sem DOI. A matriz pode manter esses casos inconclusivos quando a evidência disponível é insuficiente. |

A matriz abaixo segue a ordem de avaliação. Aplica-se a primeira condição satisfeita. [Regras de comparação e decisão](src/aluc/rules/metrics.py)

| Evidência | Veredito e interpretação |
| --- | --- |
| Exceção de escopo sem confirmação completa | **Inconclusiva.** Normas, legislação, páginas web e certos livros, teses ou relatórios sem DOI podem ter cobertura limitada. A confirmação exige título forte, autoria alta, ano aceitável e DOI correspondente quando citado. |
| DOI resolve para outra obra, com título comparável de baixa similaridade, sobrenomes avaliáveis sem interseção e ano fora da tolerância | **Alucinada.** O diagnóstico identifica um DOI cruzado e mostra a obra vinculada ao identificador. |
| DOI cruzado cuja obra citada foi localizada por outro registro | **Suspeita.** A obra existe: a ação recomendada substitui o DOI citado pelo verificado, e a correção é anexada. |
| DOI não localizado no Crossref e no Handle | **Suspeita.** A ação recomendada é conferir a transcrição do identificador. |
| Autoria impossível de avaliar, candidato ausente ou similaridade de título baixa | **Inconclusiva.** Faltam evidências para identificar a obra. |
| Nenhum sobrenome em comum | **Suspeita** de autoria incorreta se título forte e DOI correspondente identificam a obra. Nos demais casos, **inconclusiva**. |
| Título parcial ou autoria parcial | **Suspeita.** O diagnóstico indica divergência de título ou metadados. |
| Ano fora da tolerância | **Suspeita.** O diagnóstico aponta a divergência temporal. |
| Ano indeterminado ou DOI informado ainda sem resolução | **Inconclusiva.** A referência requer revisão. |
| Título forte, autoria alta, ano aceitável e DOI correspondente quando citado | **Válida.** O registro atende aos critérios da auditoria. |

Depois da matriz, um veredito alucinado ou inconclusivo, ou uma suspeita de autoria incorreta, passa a **Inconclusiva (Extração inconclusiva)** quando o título ou os autores extraídos não são confiáveis. Nesses casos, a falha na separação dos campos não serve como evidência de que a obra não existe. Quando o DOI citado resolve para uma obra dos mesmos autores e do mesmo ano, mas o título diverge, o diagnóstico aponta uma possível tradução ou subtítulo.

Antes de aplicar a matriz, há uma verificação para DOI inicialmente ausente dos registros consultados. Com título de similaridade ≥ 98% e autoria alta, um candidato que traz o mesmo DOI pode confirmá-lo. Para PDF, aceita-se também uma única troca visual no sufixo (`1` por `i` ou `l`, ou `0` por `o`) se prefixo, comprimento e ano coincidem. O diagnóstico explica a troca e recomenda usar o DOI cadastrado. Quando os sufixos diferem por um único ponto, o título é forte e autoria e ano corroboram a obra, o relatório mantém o alerta sobre o identificador citado e apresenta o DOI alternativo.

### 6. Investigar pendências e verificar correções

Um DOI cruzado pode receber uma correção já na busca inicial se outro candidato identificar a obra citada. Os demais itens sem veredito válido e sem correção ficam em **Revisão manual**. Quando o Gemini está configurado, os que têm título e autores entram em lotes de até dez, com prioridade para DOI cruzado ou não localizado.

1. O Gemini recebe a citação estruturada, o registro que o auditor já conseguiu associar, quando disponível, as métricas e o veredito. A resposta estruturada informa o índice da referência, o provedor e o texto de cada consulta proposta.
2. O Python aceita até duas consultas distintas por referência, com até 300 caracteres cada, e apenas nos provedores Crossref, OpenAlex e Semantic Scholar. Ele executa as buscas, registra o rastro e numera os candidatos retornados. Se o lote produzir candidatos, a segunda chamada ao Gemini escolhe pelos índices da referência e do candidato. Cada lote consome até duas chamadas.
3. Para aceitar uma correção, o Python exige título forte, autoria alta, ano exato e compatibilidade de tipo e edição. Quando a citação informa veículo, o nome normalizado deve coincidir. Quando informa DOI, o candidato precisa ter DOI. Uma correção de DOI cruzado deve apresentar outro identificador. Se a busca inicial indicou empate entre DOIs, o candidato só pode ser aceito pelo DOI exato da citação.
4. Nos casos de DOI cruzado, o relatório mantém o diagnóstico da citação original, rebaixa o veredito para suspeita e apresenta a correção separadamente. Nos demais, recalcula as métricas e a matriz antes de aceitar o candidato. Uma correção verificada inclui o registro, a citação e uma entrada BibTeX para copiar. Pendências sem evidência suficiente continuam disponíveis para revisão. [Investigação e geração do BibTeX](src/aluc/agent/investigation.py)

### 7. Ler e exportar o resultado

O `AuditReport` reúne nome e formato do arquivo, horário em UTC, prévia da bibliografia, avisos, resultados individuais, totais por veredito e contagens separadas de chamadas ao Gemini para extração e investigação. Cada resultado associa a citação extraída ao registro encontrado, às métricas, à categoria, ao diagnóstico, à ação recomendada e ao rastro. [Modelos de dados](src/aluc/schemas.py)

- **No Streamlit**, o último resultado fica na sessão. É possível filtrar por veredito e selecionar uma linha para comparar a citação com o registro oficial, consultar falhas e copiar uma correção. Os downloads usam `relatorio_auditoria_<nome>.<extensão>`.
- **Na CLI**, o terminal mostra progresso, avisos, totais, tabela por referência e eventuais correções. A opção `--format` aceita `md`, `json`, `pdf` ou `all` (padrão). A CLI cria o diretório indicado em `--output-dir` (padrão `./reports`) e grava `relatorio_<nome>.<extensão>`. Erros de arquivo, auditoria ou exportação são comunicados no terminal.
- **Nos arquivos**, o Markdown e o PDF apresentam o diagnóstico para leitura. O JSON serializa o relatório estruturado completo. Ao executar o comando de demonstração acima, abra `reports/relatorio_sample_references.json` e consulte `resultados[0]` para acompanhar o DOI de *Deep learning*.

| Campo no JSON | O que mostra |
| --- | --- |
| `referencia_extraida` | O trecho extraído do documento e os campos interpretados pelo parser. |
| `melhor_correspondencia_oficial` | O registro associado pelo auditor. Em um DOI cruzado, mostra o registro vinculado ao DOI original. |
| `candidato_nao_confirmado`, `dois_ambiguos` | O melhor candidato sem evidência suficiente ou os identificadores em empate, quando detectados. |
| `metricas`, `status_final`, `categoria_taxonomia` | As medidas da comparação, o resultado da matriz e a categoria atribuída. |
| `rastro_tools`, `falhas_consulta` | As operações executadas, seus resultados e os serviços que apresentaram falha. |
| `estado_investigacao`, `correcao_verificada` | A situação da revisão e, quando aprovada, a correção com metadados e BibTeX. |

### Dados enviados aos serviços externos

A aplicação lê o arquivo e isola a bibliografia no computador que executa a CLI ou no servidor que hospeda o Streamlit. As bases bibliográficas recebem os DOIs e os termos de busca, como títulos e sobrenomes. Quando configurado, o Gemini recebe trechos da bibliografia para estruturação e dados bibliográficos e candidatos para investigação. As chamadas do Gemini usam `store=False`. Os relatórios incluem trechos de referência e os termos consultados.
