# Vorbis OS

Uma tela inicial no estilo de console para o modo jogo de PCs com Linux: jogos do Steam, GOG, Epic, itch.io, Battle.net,
Ubisoft, Rockstar, Lutris e de emuladores, apps para a TV, um navegador e as configurações do computador, tudo com o controle.
Ele roda na mesma sessão do Gamescope que o Steam Big Picture e inicia o Steam quando um jogo do Steam é escolhido.

Gratuito e de código aberto (GPL-3.0). Esta versão é um pacote de pré-lançamento: o que consta como “não confirmado”
ainda não foi visto em um aparelho de verdade. A interface está disponível em alemão, inglês e português do Brasil
(Configurações › Sistema › Idioma do sistema; o padrão segue o idioma do sistema).

O Vorbis OS é um projeto independente e não tem ligação com a Sony Interactive Entertainment nem com a Valve.

## Sistemas suportados

| Sistema | Modo jogo | Situação |
|---|---|---|
| Bazzite (Fedora Atomic) | gamescope-session-plus | sistema principal; tudo o que é necessário já vem junto |
| ChimeraOS, Nobara e outros com gamescope-session-plus | gamescope-session-plus | deve funcionar (não confirmado) |
| SteamOS 3 (Steam Machine, Steam Deck) | gamescope-session da Valve | **etapa 2**: a interface precisa do WebKitGTK 6.0 e do PyGObject, que o SteamOS muito provavelmente não traz (não confirmado). Nesse caso, o `install.sh` coloca o Vorbis OS, mas não o liga, e o modo jogo continua iniciando com o Steam. O runtime virá com uma versão posterior (Flatpak). |
| Fedora, Arch, Ubuntu … sem sessão de modo jogo | – | só funciona com o pacote gamescope-session-plus (projeto ChimeraOS; Fedora COPR, Arch AUR) |

## Requisitos

Na pasta extraída, `app/couch-home --check` verifica (sem alterar nada) se tudo está presente: Python 3.10 ou mais novo,
GTK 4, WebKitGTK 6.0, Soup 3, PyGObject, Pillow, python-evdev, python-xlib, pyudev, vdf, PyYAML, gamescope e
bubblewrap. Para as partes que faltam, o `install.sh` se oferece para instalá-las com o gerenciador de pacotes (pacman, dnf ou apt
via `sudo`; o sudo pede a sua senha, o script nunca a vê). `bash install.sh --install-deps` faz isso sem perguntar e
`--no-deps` pula a etapa. Sistemas imutáveis (Bazzite, SteamOS) nunca são alterados: ele só diz o que falta. Fora essa
etapa, o instalador trabalha só na sua pasta pessoal e nunca chama sudo, pkexec, steamos-readonly, rpm-ostree nem ujust.

## Instalação

No modo desktop, abra um terminal na pasta extraída e execute:

    bash install.sh

O instalador reconhece o sistema, verifica o runtime, coloca o Vorbis OS em
`~/.local/share/couch/releases/`, confere a cópia e então pergunta: “Usar o Vorbis OS na próxima vez que o modo
jogo iniciar?” Só com um sim ele se liga:

- com o gamescope-session-plus, por um bloco marcado em `~/.config/gamescope-session-plus/sessions.d/<client>`
  (ou um arquivo próprio com exatamente esse bloco),
- no SteamOS, pelo arquivo complementar `~/.config/systemd/user/steam-launcher.service.d/50-vorbis-launcher.conf`.

Opções: `--yes` (sem perguntas; só liga com `--hook`), `--hook`, `--no-hook`, `--dry-run` (só mostra o que
aconteceria), `--status`, `--rollback`, `--no-network` (o instalador não baixa nada de qualquer forma), `--install-deps`, `--no-deps`.

## Primeira inicialização

Na próxima vez que o modo jogo iniciar, o assistente de configuração aparece após a animação de abertura: local dos jogos,
lojas, consoles e apps. Ele só instala emuladores e apps depois da sua confirmação, e somente com `flatpak --user` a partir do
Flathub. Arquivos de BIOS, chaves, firmware e jogos você traz por conta própria; o Vorbis OS não baixa nada disso.

## De volta ao Steam

- No controle, segure PS + Create + Options por 5 segundos: o Steam Big Picture inicia.
- Se o Vorbis OS não iniciar três vezes, a sessão usa sozinha a versão anterior e depois o Steam puro.
- No modo desktop: o atalho “Vorbis OS – Modo jogo desligado” (chave de emergência `~/.config/couch/disabled`); para
  voltar, “Vorbis OS – Modo jogo ligado”. “Vorbis OS – Estado” mostra a versão, os backups e o hook.
- `bash uninstall.sh` remove o hook por completo.

## O modo jogo não inicia

1. Mude para o modo desktop (no SteamOS: segure o botão de energia e escolha “Mudar para o desktop”; no Bazzite,
   escolha a sessão Plasma na tela de login).
2. Execute “Vorbis OS – Modo jogo desligado”. O próximo modo jogo será o Steam puro.
3. Veja o que está acontecendo com “Vorbis OS – Estado”; os registros ficam em `~/.local/state/couch/`
   (`supervisor.log`, `home.log`).
4. Se algo faltar ou um arquivo estiver quebrado, a sessão inicia o Steam de qualquer forma: o hook verifica, antes de
   cada inicialização, se o ponto de entrada existe e pode ser lido.

## Atualizar e voltar à versão anterior

O Vorbis OS se atualiza sozinho: uma vez por dia ele consulta o GitHub e avisa sobre uma nova
versão com uma notificação. Em Configurações › Sistema › Atualizações › Vorbis OS, “Atualizar” baixa o pacote do
GitHub, confere a soma de verificação e chama este instalador (`install.sh --yes`); a nova versão passa a valer após
“Reiniciar”. A busca diária pode ser desligada na mesma página.

Você também instala uma versão mais nova à mão da mesma forma, com `bash install.sh`. Ela fica ao lado da antiga, é
verificada e só depois ativada; as configurações permanecem. O instalador só substitui os arquivos do hook se eles
mudaram e você não os editou. `bash install.sh --rollback` volta para a versão anterior.

## Desinstalação

    bash uninstall.sh

Remove o bloco ou o arquivo próprio em `sessions.d` (apenas se estiverem inalterados), o arquivo complementar no
SteamOS, os atalhos do desktop e todas as versões. Configurações, biblioteca e estado permanecem, exceto com
`--purge-data`: então `~/.config/couch`, `~/.local/share/couch`, `~/.local/state/couch`, `~/.cache/couch` e a
regra do WirePlumber do Vorbis OS vão para a lixeira. Nunca são tocados `~/Games` (jogos, prefixos,
backups), arquivos do Steam, versões do Proton, downloads e Flatpaks; os Flatpaks instalados pelo assistente
são listados pelo `uninstall.sh` com o comando para você mesmo removê-los (`flatpak uninstall --user <id>`).

## O que é baixado depois

Só quando você inicia isso no console: legendary (GPL-3.0) para jogos da Epic, umu-launcher (GPL-3.0) para
jogos do Windows, variantes do Proton (Proton-CachyOS, GE-Proton) do GitHub, o XAudio2 da Microsoft para alguns jogos
(sob a licença da Microsoft), emuladores e apps do Flathub. Nada disso está no pacote.

## Privacidade

Sem telemetria. Os logins nas lojas rodam no navegador embutido; chaves e dados de acesso ficam apenas no seu
computador (arquivos com permissão 0600).

## Permissões do sistema

Algumas configurações do sistema precisam da sua senha (sudo), por exemplo para que o touchpad do DualSense não mova
o mouse ao mesmo tempo nos jogos. Se quiser, você as configura no próprio Vorbis OS, em Configurações › Sistema ›
Permissões do sistema, com o controle. Cada permissão aparece ali com uma explicação e pode ser removida de novo.
A senha vai apenas para o sudo e não é guardada em lugar nenhum. Sem as permissões, o Vorbis OS funciona do mesmo jeito.

## Licença

Copyright (C) 2026 Os autores do Vorbis OS

Este programa é software livre: você pode redistribuí-lo e/ou modificá-lo sob os termos da GNU General Public License,
versão 3, conforme publicada pela Free Software Foundation. Ele é distribuído na esperança de que seja útil, mas SEM
QUALQUER GARANTIA, nem mesmo a garantia implícita de COMERCIALIZAÇÃO ou de ADEQUAÇÃO A UM PROPÓSITO ESPECÍFICO. O texto
completo está em `LICENSE` (vale o original em inglês).

Partes de terceiros mantêm suas próprias licenças: `THIRD-PARTY.md`.

## Marcas

PlayStation, PS5 e DualSense são marcas da Sony Interactive Entertainment. Steam e Steam Deck são marcas
da Valve Corporation. Todas as outras marcas pertencem aos seus proprietários. Elas só são citadas para identificar os
dispositivos e serviços com os quais o Vorbis OS trabalha.
