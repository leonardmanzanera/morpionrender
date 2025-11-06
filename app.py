import random



"""
L'application tourne désormais en mode "threading" pour Socket.IO et ne
dépend plus de la bibliothèque ``eventlet``. Les appels d'importation et de
monkey‑patch d'eventlet ont été supprimés afin d'éviter des erreurs lorsque
ce module n'est pas installé.
"""

from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit, join_room, leave_room
import uuid
import os
from game import GameLogic

# --- Configuration Flask & Socket.IO ---
app = Flask(__name__)
app.config['SECRET_KEY'] = 'morpion123'

# Utilisation de ``eventlet`` comme moteur asynchrone si disponible.  Sur
# Render, l'application est servie via un worker eventlet (voir Procfile), ce
# qui permet le support complet de WebSocket. Les paramètres ``ping_interval``
# et ``ping_timeout`` améliorent la tolérance aux latences et aux
# micro‑coupures de connexion, notamment sur mobile.
socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="eventlet",
    ping_interval=25,
    ping_timeout=20,
)

# --- États en mémoire (jeu multi) ---
games = {}            # room -> GameLogic
players = {}          # sid  -> {'room': room, 'symbol': 'X'|'O'|'S', 'name': str}
replay_votes = {}     # room -> set(sid)
starting_symbol = {}  # room -> 'X' or 'O' (joueur qui commence la prochaine partie)
game_summaries = {}   # room -> dict résumé pour le dashboard
last_move = {}        # room -> dernier index joué (int) ou None

# --- LOBBY ---
lobby = {}            # sid -> name (inscrits au tournoi)

# --- TOURNOI ELIMINATION SIMPLE ---
tournament = {
    'active': False,
    'round_index': -1,
    'rounds': [],
    'pending_participants': [],
    'room_to_match': {}
}

TOURNAMENT_MAX_PAIRS = 15  # 15 parties simultanées max

# Mot de passe secret pour la réinitialisation d'un tournoi en cours.
# Peut être modifié pour adapter la sécurité. Si un événement `tournament_reset`
# est émis avec ce mot de passe, le tournoi en cours sera annulé et tous les
# participants seront déconnectés afin qu'ils puissent se réinscrire.
SECRET_PASSWORD = os.environ.get('TOURNOI_SECRET', 'secret2025')

def reset_tournament():
    """
    Supprime entièrement le tournoi en cours et réinitialise toutes les données
    de matches. Cette opération déconnecte les joueurs impliqués dans le
    tournoi afin qu'ils puissent se réinscrire à un prochain tournoi.
    """
    # Si pas de tournoi actif, simplement vider le lobby
    if not tournament['active']:
        lobby.clear()
        emit_lobby_update()
        return
    # Identifier toutes les rooms associées au tournoi en cours
    rooms_to_reset = list(tournament['room_to_match'].keys())
    # Déconnecter les joueurs et nettoyer chaque room
    for room in rooms_to_reset:
        # Pour tous les joueurs dans cette room
        for sid, pdata in list(players.items()):
            if pdata.get('room') == room:
                try:
                    # Envoyer un événement de fermeture côté client
                    socketio.emit('force_clear', {}, room=sid)
                    # Quitter la room proprement
                    leave_room(room, sid=sid)
                except Exception:
                    pass
                # Déconnecter la socket du client pour l'obliger à se reconnecter
                try:
                    socketio.disconnect(sid)
                except Exception:
                    pass
                # Supprimer des joueurs actifs
                players.pop(sid, None)
        # Nettoyer la room et informer le dashboard
        cleanup_empty_room(room)
    # Réinitialiser la structure de tournoi
    tournament['active'] = False
    tournament['round_index'] = -1
    tournament['rounds'] = []
    tournament['pending_participants'] = []
    tournament['room_to_match'] = {}
    # Vider le lobby
    lobby.clear()
    emit_lobby_update()

# ===============================================================
# 📦 UTILITAIRES
# ===============================================================

def generate_short_room_code():
    """Crée un code court de 4 caractères alphanumériques, unique."""
    while True:
        code = str(uuid.uuid4())[:4].upper()
        if code not in games:
            return code

def room_players(room):
    """Retourne dict {'X': name|None, 'O': name|None} et liste des spectateurs."""
    x = o = None
    specs = []
    for sid, p in players.items():
        if p['room'] != room:
            continue
        if p['symbol'] == 'X':
            x = p.get('name') or 'X'
        elif p['symbol'] == 'O':
            o = p.get('name') or 'O'
        elif p['symbol'] == 'S':
            specs.append(p.get('name') or 'Spectateur')
    return {'X': x, 'O': o}, specs

def compute_status(game: GameLogic):
    if game.game_over:
        if game.is_full() and not game.is_winner('X') and not game.is_winner('O'):
            return "draw"
        return "finished"
    return "playing"

def build_summary(room: str):
    game = games[room]
    pj, _ = room_players(room)
    return {
        "room": room,
        "grid": game.grid_vals,
        "turn": game.turn,
        "players": {"X": pj["X"], "O": pj["O"]},
        "status": compute_status(game),
        "last_move": last_move.get(room, None)
    }

def upsert_summary_and_emit(room: str, event_name: str = "dashboard_update", extra: dict | None = None):
    game_summaries[room] = build_summary(room)
    payload = {"summary": game_summaries[room]}
    if extra:
        payload.update(extra)
    socketio.emit(event_name, payload, room="dashboard")

def emit_room_info(room):
    pj, specs = room_players(room)
    socketio.emit('room_info', {'players': pj, 'spectators': specs}, room=room)
    upsert_summary_and_emit(room, "dashboard_roominfo")

def emit_lobby_update():
    names = list(lobby.values())
    socketio.emit('dashboard_lobby', {'lobby': names}, room="dashboard")

def dashboard_bracket_broadcast(full_snapshot=False):
    """Envoie l'état du bracket au dashboard."""
    data = {
        'active': tournament['active'],
        'round_index': tournament['round_index'],
        'rounds': []
    }
    for rnd in tournament['rounds']:
        data['rounds'].append([
            {
                'room': m.get('room'),
                'x_name': m.get('x_name'),
                'o_name': m.get('o_name'),
                'status': m.get('status'),
                'winner_name': m.get('winner_name')
            } for m in rnd
        ])
    evt = 'dashboard_bracket_snapshot' if full_snapshot else 'dashboard_bracket_update'
    socketio.emit(evt, data, room="dashboard")

def get_room_sids(room):
    """Retrouve les sids X et O d'une room."""
    x_sid = o_sid = None
    for sid, p in players.items():
        if p['room'] == room:
            if p['symbol'] == 'X':
                x_sid = sid
            elif p['symbol'] == 'O':
                o_sid = sid
    return x_sid, o_sid

def cleanup_empty_room(room):
    """Supprime une room vide (aucun joueur n'y pointe) et notifie dashboard."""
    if room in games and not any(p['room'] == room for p in players.values()):
        games.pop(room, None)
        replay_votes.pop(room, None)
        starting_symbol.pop(room, None)
        last_move.pop(room, None)
        game_summaries.pop(room, None)
        socketio.emit("dashboard_remove", {"room": room}, room="dashboard")

def notify_new_match(sid: str, symbol: str, room_code: str, game: GameLogic):
    """Ferme l'overlay côté client et démarre la partie sur l'écran du joueur."""
    # Fermeture forcée de l'overlay (sécurité)
    socketio.emit('force_clear', {}, room=sid)
    # Start game
    socketio.emit('start_game', {
        'grid': game.grid_vals, 'turn': game.turn, 'room': room_code, 'my_symbol': symbol
    }, room=sid)

# ===============================================================
# 🌐 ROUTES
# ===============================================================

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/dashboard')
def dashboard():
    return render_template('dashboard.html')

# ===============================================================
# 🧩 DASHBOARD SOCKETS
# ===============================================================

@socketio.on('dashboard_subscribe')
def dashboard_subscribe():
    join_room("dashboard")
    # Snapshot des rooms actives
    active_rooms = []
    for room_code, game in games.items():
        has_any = any(p['room'] == room_code for p in players.values())
        if has_any:
            game_summaries[room_code] = build_summary(room_code)
            active_rooms.append(game_summaries[room_code])
    emit("dashboard_snapshot", {"summaries": active_rooms, "lobby": list(lobby.values())})
    dashboard_bracket_broadcast(full_snapshot=True)

# ===============================================================
# 🏆 TOURNOI (INSCRIPTION & ELIMINATION SIMPLE)
# ===============================================================

@socketio.on('tournament_register')
def tournament_register(data):
    name = (data or {}).get('name', '').strip() or 'Anonyme'
    if request.sid in players and players[request.sid].get('room'):
        emit('error', {'msg': "Tu es déjà dans une partie."})
        return
    lobby[request.sid] = name
    emit_lobby_update()
    emit('tournament_registered', {'ok': True})

@socketio.on('tournament_unregister')
def tournament_unregister():
    if request.sid in lobby:
        lobby.pop(request.sid, None)
        emit_lobby_update()
    emit('tournament_registered', {'ok': False})

@socketio.on('tournament_start_elim')
def tournament_start_elim():
    """Démarre un tournoi à élimination simple avec les inscrits du lobby."""
    if tournament['active']:
        # déjà en cours, ignore
        dashboard_bracket_broadcast(full_snapshot=True)
        return

    entries = list(lobby.items())  # [(sid, name)]
    lobby.clear()
    emit_lobby_update()

    matches = []
    i = 0
    total_pairs = 0
    while i + 1 < len(entries) and total_pairs < TOURNAMENT_MAX_PAIRS:
        (sid1, name1), (sid2, name2) = entries[i], entries[i+1]
        room = generate_short_room_code()
        game = GameLogic()
        game.turn = 'O'
        games[room] = game
        replay_votes[room] = set()
        starting_symbol[room] = 'O'
        last_move[room] = None

        # Assigner joueurs -> room
        join_room(room, sid=sid1)
        join_room(room, sid=sid2)
        players[sid1] = {'room': room, 'symbol': 'X', 'name': name1}
        players[sid2] = {'room': room, 'symbol': 'O', 'name': name2}

        # Forcer clear + démarrer sur leurs écrans
        notify_new_match(sid1, 'X', room, game)
        notify_new_match(sid2, 'O', room, game)

        emit_room_info(room)
        upsert_summary_and_emit(room, "dashboard_update", {"reason": "tournament_round"})

        # Initialiser un dictionnaire représentant un match. Le champ
        # ``draw_count`` est ajouté afin de compter le nombre de matches nuls
        # consécutifs. Si ce compteur atteint 2, un vainqueur sera tiré au hasard.
        m = {
            'room': room,
            'x_sid': sid1, 'x_name': name1,
            'o_sid': sid2, 'o_name': name2,
            'status': 'playing',
            'winner_sid': None,
            'winner_name': None,
            'draw_count': 0,
        }
        matches.append(m)
        tournament['room_to_match'][room] = (0, len(matches)-1)

        i += 2
        total_pairs += 1

    pending = []
    while i < len(entries):
        sid, name = entries[i]
        pending.append((sid, name))
        i += 1

    tournament['active'] = True
    tournament['round_index'] = 0
    tournament['rounds'] = [matches]
    tournament['pending_participants'] = pending

    dashboard_bracket_broadcast(full_snapshot=True)
    socketio.emit('tournament_created', {'rooms': [m['room'] for m in matches]}, room="dashboard")

def _all_matches_done(round_idx):
    return all(m['status'] in ('done', 'bye') for m in tournament['rounds'][round_idx])

def _collect_round_winners(round_idx):
    winners = []
    for m in tournament['rounds'][round_idx]:
        if m['status'] == 'done':
            winners.append((m['winner_sid'], m['winner_name']))
        elif m['status'] == 'bye':
            winners.append((m['x_sid'], m['x_name']))
    return winners + tournament['pending_participants']

@socketio.on('tournament_next_round')
def tournament_next_round():
    """Crée le round suivant à partir des vainqueurs du round courant."""
    if not tournament['active']:
        return
    ri = tournament['round_index']
    if ri < 0 or ri >= len(tournament['rounds']):
        return
    if not _all_matches_done(ri):
        dashboard_bracket_broadcast()
        return

    winners = _collect_round_winners(ri)
    tournament['pending_participants'] = []

    # Si 1 seul vainqueur => champion !
    if len(winners) <= 1:
        champion_name = winners[0][1] if len(winners) == 1 else "(aucun)"
        tournament['active'] = False
        socketio.emit('tournament_champion', {'name': champion_name}, room="dashboard")
        dashboard_bracket_broadcast(full_snapshot=True)
        return

    next_matches = []
    created_rooms = []
    prev_round_rooms = [m['room'] for m in tournament['rounds'][ri] if m.get('room')]

    i = 0
    while i + 1 < len(winners):
        (sid1, name1), (sid2, name2) = winners[i], winners[i+1]

        # Quitter proprement les anciennes rooms des gagnants (s'ils en ont encore une)
        if sid1 in players and players[sid1].get('room'):
            try:
                leave_room(players[sid1]['room'], sid=sid1)
            except Exception:
                pass
        if sid2 in players and players[sid2].get('room'):
            try:
                leave_room(players[sid2]['room'], sid=sid2)
            except Exception:
                pass

        # Créer la nouvelle room et l'état de jeu
        room = generate_short_room_code()
        game = GameLogic()
        game.turn = 'O'
        games[room] = game
        replay_votes[room] = set()
        starting_symbol[room] = 'O'
        last_move[room] = None

        # Assigner les gagnants à la nouvelle room
        join_room(room, sid=sid1)
        join_room(room, sid=sid2)
        players[sid1] = {'room': room, 'symbol': 'X', 'name': name1}
        players[sid2] = {'room': room, 'symbol': 'O', 'name': name2}

        # Fermeture overlay + démarrage partie sur leurs écrans
        notify_new_match(sid1, 'X', room, game)
        notify_new_match(sid2, 'O', room, game)

        emit_room_info(room)
        upsert_summary_and_emit(room, "dashboard_update", {"reason": "tournament_round"})

        m = {
            'room': room,
            'x_sid': sid1, 'x_name': name1,
            'o_sid': sid2, 'o_name': name2,
            'status': 'playing',
            'winner_sid': None,
            'winner_name': None,
            'draw_count': 0,
        }
        next_matches.append(m)
        created_rooms.append(room)

        i += 2

    # Si impair, dernier vainqueur reçoit un "bye"
    if i < len(winners):
        sid, name = winners[i]
        next_matches.append({
            'room': None,
            'x_sid': sid, 'x_name': name, 'o_sid': None, 'o_name': None,
            'status': 'bye',
            'winner_sid': sid, 'winner_name': name
        })

    # Màj bracket / index de round
    tournament['rounds'].append(next_matches)
    tournament['round_index'] += 1

    # Reconstruire room_to_match
    tournament['room_to_match'].clear()
    for r_index, rnd in enumerate(tournament['rounds']):
        for m_index, m in enumerate(rnd):
            if m.get('room'):
                tournament['room_to_match'][m['room']] = (r_index, m_index)

    # Nettoyage des anciennes rooms
    for old_room in prev_round_rooms:
        cleanup_empty_room(old_room)

    dashboard_bracket_broadcast(full_snapshot=True)
    socketio.emit('tournament_created', {'rooms': created_rooms}, room="dashboard")

@socketio.on('tournament_reset')
def tournament_reset(data):
    """
    Réinitialise complètement un tournoi actif en cours d'exécution. Ce handler
    attend un mot de passe fourni par le tableau de bord dans `data['password']`.
    Si le mot de passe est correct, tous les matches et rooms du tournoi sont
    supprimés, les joueurs sont déconnectés et le bracket est remis à zéro.
    """
    password = (data or {}).get('password')
    # Vérifier le mot de passe reçu
    if password != SECRET_PASSWORD:
        emit('error', {'msg': 'Mot de passe incorrect.'}, room=request.sid)
        return
    # Réinitialiser complètement le tournoi
    reset_tournament()
    # Notifier le tableau de bord que l'opération a réussi
    socketio.emit('tournament_reset_ok', {}, room="dashboard")
    # Rafraîchir le bracket côté dashboard
    dashboard_bracket_broadcast(full_snapshot=True)

# ===============================================================
# 🧩 JEU (multi-room)
# ===============================================================

@socketio.on('create_game')
def create_game(data=None):
    name = (data or {}).get('name', '').strip() or 'Anonyme'
    room = generate_short_room_code()
    game = GameLogic()
    game.turn = 'O'
    games[room] = game
    replay_votes[room] = set()
    starting_symbol[room] = 'O'
    last_move[room] = None

    join_room(room)
    players[request.sid] = {'room': room, 'symbol': 'X', 'name': name}

    emit('game_created', {'room': room})
    notify_new_match(request.sid, 'X', room, game)

    emit_room_info(room)
    upsert_summary_and_emit(room, "dashboard_update", {"reason": "create"})

@socketio.on('join_game')
def join_game(data):
    room = data.get('room', '').strip().upper()
    name = data.get('name', '').strip() or 'Anonyme'

    if room not in games:
        emit('error', {'msg': 'Partie introuvable'})
        return

    current_players = [p for p in players.values() if p['room'] == room and p['symbol'] in ('X', 'O')]
    symbol = 'O' if len(current_players) == 1 and current_players[0]['symbol'] == 'X' else None
    if symbol is None and len(current_players) < 2:
        symbol = 'O'
    if symbol is None:
        symbol = 'S'

    join_room(room)
    players[request.sid] = {'room': room, 'symbol': symbol, 'name': name}

    game = games[room]
    socketio.emit('start_game', {
        'grid': game.grid_vals, 'turn': game.turn, 'room': room, 'my_symbol': symbol
    }, room=request.sid)

    emit_room_info(room)
    upsert_summary_and_emit(room, "dashboard_update", {"reason": "join"})

@socketio.on('play')
def play(data):
    player = players.get(request.sid)
    if not player or player['room'] not in games:
        return

    if player['symbol'] == 'S':
        emit('error', {'msg': 'Mode spectateur : impossible de jouer'}, room=request.sid)
        return

    room = player['room']
    game = games[room]
    idx = data.get('idx')

    if not isinstance(idx, int) or not (0 <= idx <= 8):
        emit('error', {'msg': 'Coup invalide'}, room=request.sid)
        return
    if game.turn != player['symbol']:
        emit('error', {'msg': "Ce n'est pas ton tour !"}, room=request.sid)
        return
    if game.game_over or game.grid_vals[idx] != ' ':
        return

    game.place(idx, game.turn)
    last_move[room] = idx

    # Victoire ?
    if game.is_winner(game.turn):
        winner_symbol = game.turn
        emit('win', {'winner': winner_symbol}, room=room)
        game.game_over = True
        upsert_summary_and_emit(room, "dashboard_result", {"result": f"win:{winner_symbol}"})

        # Maj bracket si room du tournoi
        if tournament['active'] and room in tournament['room_to_match']:
            ri, mi = tournament['room_to_match'][room]
            match = tournament['rounds'][ri][mi]
            x_sid, o_sid = get_room_sids(room)
            if winner_symbol == 'X':
                match['winner_sid'] = x_sid
                match['winner_name'] = players[x_sid]['name'] if x_sid in players else match['x_name']
            else:
                match['winner_sid'] = o_sid
                match['winner_name'] = players[o_sid]['name'] if o_sid in players else match['o_name']
            match['status'] = 'done'
            dashboard_bracket_broadcast()

            if _all_matches_done(ri):
                socketio.emit('tournament_round_complete', {'round_index': ri}, room="dashboard")
        return

    # Match nul ?
    if game.is_full():
        # Gestion spécifique si la partie fait partie d'un tournoi. Un seul match nul
        # est autorisé ; en cas de second match nul, un vainqueur est tiré au hasard
        # pour éviter de retarder le tournoi.
        if tournament['active'] and room in tournament['room_to_match']:
            ri, mi = tournament['room_to_match'][room]
            match = tournament['rounds'][ri][mi]
            # Incrémenter le compteur de nuls
            match['draw_count'] = match.get('draw_count', 0) + 1
            if match['draw_count'] == 1:
                # Premier match nul : rematch avec inversion du symbole initial
                emit('draw', room=room)
                game.game_over = True
                upsert_summary_and_emit(room, "dashboard_result", {"result": "draw"})
                new_game = GameLogic()
                prev_starter = starting_symbol.get(room, 'O')
                new_starter = 'X' if prev_starter == 'O' else 'O'
                starting_symbol[room] = new_starter
                new_game.turn = new_starter
                games[room] = new_game
                last_move[room] = None
                socketio.emit('reset_game', {'grid': new_game.grid_vals, 'turn': new_game.turn}, room=room)
                upsert_summary_and_emit(room, "dashboard_reset", {"reason": "tournament_rematch"})
            else:
                # Second match nul : désigner aléatoirement un gagnant
                winner_symbol = random.choice(['X', 'O'])
                x_sid, o_sid = get_room_sids(room)
                if winner_symbol == 'X':
                    match['winner_sid'] = x_sid
                    match['winner_name'] = players[x_sid]['name'] if x_sid in players else match['x_name']
                else:
                    match['winner_sid'] = o_sid
                    match['winner_name'] = players[o_sid]['name'] if o_sid in players else match['o_name']
                match['status'] = 'done'
                # Notifier les joueurs de la victoire arbitraire
                emit('win', {'winner': winner_symbol}, room=room)
                game.game_over = True
                upsert_summary_and_emit(room, "dashboard_result", {"result": f"win:{winner_symbol}"})
                # Mettre à jour le bracket et vérifier la fin du round
                dashboard_bracket_broadcast()
                if _all_matches_done(ri):
                    socketio.emit('tournament_round_complete', {'round_index': ri}, room="dashboard")
            return
        else:
            # Pas de tournoi ou room non liée au tournoi : match nul classique
            emit('draw', room=room)
            game.game_over = True
            upsert_summary_and_emit(room, "dashboard_result", {"result": "draw"})
            return

    # Continue
    game.swap_turn()
    socketio.emit('update', {'grid': game.grid_vals, 'turn': game.turn}, room=room)
    upsert_summary_and_emit(room, "dashboard_update", {"reason": "swap"})

@socketio.on('replay_request')
def replay_request():
    player = players.get(request.sid)
    if not player:
        return
    room = player['room']
    if room not in games:
        return

    if tournament['active'] and room in tournament['room_to_match']:
        emit('error', {'msg': "En tournoi, la revanche n'est pas disponible ici."}, room=request.sid)
        return

    if player['symbol'] in ('X', 'O'):
        replay_votes.setdefault(room, set()).add(request.sid)
    votes = replay_votes.get(room, set())
    sids_in_room = [sid for sid, p in players.items() if p['room'] == room and p['symbol'] in ('X', 'O')]

    emit('replay_waiting', {'count': len(votes), 'total': len(sids_in_room)}, room=room)

    if len(sids_in_room) >= 2 and len(votes) >= 2:
        new_game = GameLogic()
        previous_starter = starting_symbol.get(room, 'O')
        new_starter = 'X' if previous_starter == 'O' else 'O'
        starting_symbol[room] = new_starter
        new_game.turn = new_starter
        games[room] = new_game
        replay_votes[room] = set()
        last_move[room] = None

        socketio.emit('reset_game', {'grid': new_game.grid_vals, 'turn': new_game.turn}, room=room)
        upsert_summary_and_emit(room, "dashboard_reset", {"reason": "replay"})

@socketio.on('chat_msg')
def chat_msg(data):
    player = players.get(request.sid)
    if not player:
        return
    room = player['room']
    msg = (data.get('text') or '').strip()
    if not msg:
        return
    name = player.get('name') or 'Anonyme'
    symbol = player.get('symbol') or 'S'
    emit('chat_msg', {'name': name, 'text': msg, 'symbol': symbol}, room=room)

@socketio.on('disconnect')
def disconnect():
    if request.sid in lobby:
        lobby.pop(request.sid, None)
        emit_lobby_update()

    if request.sid in players:
        p = players[request.sid]
        room = p['room']
        del players[request.sid]

        if room in replay_votes:
            replay_votes[room].discard(request.sid)

        if room in games and any(pl['room'] == room for pl in players.values()):
            emit_room_info(room)
            upsert_summary_and_emit(room, "dashboard_update", {"reason": "disconnect"})
        else:
            cleanup_empty_room(room)

# 🚀 Lancement (ouvert à tous sur ton réseau local)
if __name__ == '__main__':
    # Démarrage du serveur Socket.IO avec détection automatique d'un port libre.
    # On lit la variable d'environnement PORT pour déterminer le port souhaité,
    # sinon 5000 est utilisé par défaut. Si le port est déjà occupé, le serveur
    # tente les ports suivants jusqu'à en trouver un de disponible (10 essais).
    try:
        port = int(os.environ.get('PORT', 5000))
    except Exception:
        port = 5000
    max_attempts = 10
    for attempt in range(max_attempts):
        try:
            socketio.run(
                app,
                host='0.0.0.0',
                port=port,
                debug=False,
                allow_unsafe_werkzeug=True
            )
            break
        except OSError as e:
            if getattr(e, 'errno', None) in (48, 98):
                print(f"Port {port} déjà utilisé, tentative avec le port {port + 1}")
                port += 1
                continue
            else:
                raise
    else:
        raise RuntimeError("Aucun port libre trouvé après plusieurs tentatives.")

