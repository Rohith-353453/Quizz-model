# =====================================================================
# EVENTLET MONKEY PATCHING - MUST BE AT THE ABSOLUTE TOP
# Before ANY other imports including standard library
# =====================================================================
import eventlet
eventlet.monkey_patch()

# Now safe to import everything else
from flask import Flask, render_template, request, redirect, url_for, flash
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from flask_socketio import SocketIO, emit, join_room, leave_room
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from bson import ObjectId
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
import os
import json
from datetime import datetime
import secrets

load_dotenv()

app = Flask(__name__, template_folder='templates')
app.secret_key = os.getenv('SECRET_KEY', secrets.token_hex(32))
app.config['MONGO_URI'] = os.getenv('MONGO_URI')

# =====================================================================
# FLASK-SOCKETIO INITIALIZATION (eventlet backend)
# =====================================================================
# Suppress noisy eventlet socket cleanup errors
import logging
class SocketErrorFilter(logging.Filter):
    def filter(self, record):
        # Filter out the noisy "Bad file descriptor" errors from eventlet
        msg = record.getMessage()
        if 'Bad file descriptor' in msg or 'socket shutdown error' in msg:
            return False
        return True

# Apply filter to werkzeug/engineio loggers
logging.getLogger('werkzeug').addFilter(SocketErrorFilter())
logging.getLogger('engineio.server').addFilter(SocketErrorFilter())
logging.getLogger('socketio.server').addFilter(SocketErrorFilter())

socketio = SocketIO(
    app,
    async_mode='eventlet',
    cors_allowed_origins="*",
    logger=False,  # Disable verbose logging (app is stable now)
    engineio_logger=False,  # Disable verbose logging
    ping_timeout=60,
    ping_interval=25
)

# =====================================================================
# GLOBAL STATE FOR LIVE QUIZ ARENA (in-memory, single instance)
# =====================================================================
# Structure: { quiz_id: { user_id: {'username': str, 'sid': str} } }
live_players = {}

# Structure: { quiz_id: { user_id: score } }
live_scores = {}

# Structure: { quiz_id: { 'current_question': int, 'started': bool, 'master_id': str } }
live_quiz_state = {}

# Structure: { quiz_id: set(user_ids) } - Players who signaled ready on live quiz page
live_ready_players = {}

# =====================================================================
# LAZY MONGODB CONNECTION
# =====================================================================
client = None
db = None

def get_db():
    global client, db
    if client is None:
        mongo_uri = app.config['MONGO_URI']
        if not mongo_uri:
            raise ValueError("MONGO_URI not set. Check environment variables.")
        client = MongoClient(
            mongo_uri,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            maxPoolSize=50,
            retryWrites=True
        )
        db = client['flux_db']
    return db

def get_collections():
    db = get_db()
    return db['users'], db['quizzes'], db['results']

MAX_QUESTIONS = 50
VALID_QUESTION_TYPES = {'mcq', 'tf', 'short'}

def normalize_quiz_payload(payload):
    """Validate and normalize the shared manual/JSON quiz contract."""
    if not isinstance(payload, dict):
        raise ValueError('Quiz data must be an object')

    title = str(payload.get('title', '')).strip()
    subject = str(payload.get('subject', '')).strip()
    if not title:
        raise ValueError('Quiz title is required')
    if not subject:
        raise ValueError('Quiz subject is required')

    try:
        duration_minutes = int(payload.get('duration_minutes'))
    except (TypeError, ValueError):
        raise ValueError('Duration must be a positive number of minutes')
    if duration_minutes <= 0:
        raise ValueError('Duration must be a positive number of minutes')

    raw_questions = payload.get('questions')
    if not isinstance(raw_questions, list):
        raise ValueError('Questions must be an array')
    if not 1 <= len(raw_questions) <= MAX_QUESTIONS:
        raise ValueError(f'Questions must contain between 1 and {MAX_QUESTIONS} items')

    questions = []
    for index, raw_question in enumerate(raw_questions, start=1):
        prefix = f'Question {index}:'
        if not isinstance(raw_question, dict):
            raise ValueError(f'{prefix} must be an object')

        q_type = str(raw_question.get('type', '')).strip().lower()
        if q_type not in VALID_QUESTION_TYPES:
            raise ValueError(f'{prefix} type must be mcq, tf, or short')

        text = str(raw_question.get('text', '')).strip()
        answer = str(raw_question.get('answer', '')).strip()
        if not text:
            raise ValueError(f'{prefix} text is required')
        if not answer:
            raise ValueError(f'{prefix} answer is required')

        try:
            points = int(raw_question.get('points'))
        except (TypeError, ValueError):
            raise ValueError(f'{prefix} points must be a positive number')
        if points <= 0:
            raise ValueError(f'{prefix} points must be a positive number')

        try:
            time_limit_seconds = int(raw_question.get('time_limit_seconds'))
        except (TypeError, ValueError):
            raise ValueError(f'{prefix} time_limit_seconds must be a positive number')
        if time_limit_seconds <= 0:
            raise ValueError(f'{prefix} time_limit_seconds must be a positive number')

        question = {
            'type': q_type,
            'text': text,
            'answer': answer.upper() if q_type == 'tf' else answer,
            'points': points,
            'time_limit_seconds': time_limit_seconds
        }

        if q_type == 'mcq':
            options = raw_question.get('options')
            if not isinstance(options, list):
                raise ValueError(f'{prefix} options must be an array for MCQ')
            normalized_options = [str(option).strip() for option in options if str(option).strip()]
            if len(normalized_options) < 2:
                raise ValueError(f'{prefix} needs at least 2 valid MCQ options')
            if question['answer'] not in normalized_options:
                raise ValueError(f'{prefix} correct answer does not match any MCQ option')
            question['options'] = normalized_options

        questions.append(question)

    return {
        'title': title,
        'subject': subject,
        'duration_minutes': duration_minutes,
        'questions': questions
    }

def quiz_document(payload, user_id):
    """Build the stored document while retaining legacy aliases for old views/data."""
    return {
        **payload,
        'duration': payload['duration_minutes'],
        'createdBy': ObjectId(user_id),
        'date': datetime.now()
    }

def quiz_duration_minutes(quiz):
    return int(quiz.get('duration_minutes', quiz.get('duration', 0)))

def question_time_limit(question):
    return int(question.get(
        'time_limit_seconds',
        question.get('time_limit', question.get('time', 30))
    ))

# =====================================================================
# FLASK-LOGIN SETUP
# =====================================================================
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

class User(UserMixin):
    def __init__(self, id, username, role):
        self.id = str(id)
        self.username = username
        self.role = role

@login_manager.user_loader
def load_user(user_id):
    try:
        users, _, _ = get_collections()
        user_data = users.find_one({'_id': ObjectId(user_id)})
        if user_data:
            return User(str(user_data['_id']), user_data['username'], user_data['role'])
    except Exception as e:
        print(f"Error loading user: {e}")
    return None

@app.errorhandler(500)
def internal_server_error(e):
    return render_template('500.html', error=e), 500

# =====================================================================
# HEALTH CHECK ENDPOINT (keeps Render instance warm)
# =====================================================================
@app.route('/health')
def health_check():
    """Health check endpoint for monitoring and keeping instance warm"""
    return {'status': 'healthy', 'timestamp': datetime.now().isoformat()}, 200

# =====================================================================
# SOCKETIO EVENT HANDLERS
# =====================================================================
@socketio.on('ping')
def handle_ping():
    """Handle keep-alive ping from client"""
    emit('pong', {'timestamp': datetime.now().isoformat()})

@socketio.on('connect')
def handle_connect():
    print(f"[SocketIO] Client connected: {request.sid}")

@socketio.on('disconnect')
def handle_disconnect():
    print(f"[SocketIO] Client disconnected: {request.sid}")
    # Clean up player from any live quiz rooms
    for quiz_id in list(live_players.keys()):
        players = live_players.get(quiz_id, {})
        for user_id, info in list(players.items()):
            if info.get('sid') == request.sid:
                del live_players[quiz_id][user_id]
                # Broadcast updated player list
                emit('player_list', {
                    'players': [
                        {'user_id': uid, 'username': p['username']}
                        for uid, p in live_players.get(quiz_id, {}).items()
                    ]
                }, room=f"quiz_{quiz_id}")
                print(f"[SocketIO] Removed {info['username']} from quiz {quiz_id}")

@socketio.on('join_lobby')
def handle_join_lobby(data):
    """Handle player joining a live quiz lobby"""
    quiz_id = data.get('quiz_id')
    user_id = data.get('user_id')
    username = data.get('username')
    
    if not quiz_id or not user_id or not username:
        emit('error', {'message': 'Missing required data'})
        return
    
    room = f"quiz_{quiz_id}"
    
    # Initialize quiz in live_players if not exists
    if quiz_id not in live_players:
        live_players[quiz_id] = {}
    
    # Check if this is a rejoin (player was previously in this quiz)
    is_rejoin = user_id in live_players.get(quiz_id, {})
    previous_score = 0
    if quiz_id in live_scores and user_id in live_scores[quiz_id]:
        previous_score = live_scores[quiz_id][user_id]
    
    # Add player to the room
    join_room(room)
    live_players[quiz_id][user_id] = {
        'username': username,
        'sid': request.sid
    }
    
    # Initialize or keep existing score for this player
    if quiz_id not in live_scores:
        live_scores[quiz_id] = {}
    if user_id not in live_scores[quiz_id]:
        live_scores[quiz_id][user_id] = 0
    
    # Check if quiz is already in progress (for rejoin support)
    quiz_state = live_quiz_state.get(quiz_id, {})
    is_quiz_started = quiz_state.get('started', False)
    
    if is_rejoin:
        print(f"[SocketIO] {username} REJOINED quiz {quiz_id} (score: {previous_score})")
    else:
        print(f"[SocketIO] {username} joined lobby for quiz {quiz_id}")
    
    # Broadcast updated player list to everyone in the room
    emit('player_list', {
        'players': [
            {'user_id': uid, 'username': p['username']}
            for uid, p in live_players[quiz_id].items()
        ]
    }, room=room)
    
    # Confirm join to the player with rejoin info
    emit('joined', {
        'message': 'You rejoined the quiz' if is_rejoin else 'You joined the lobby',
        'quiz_id': quiz_id,
        'is_rejoin': is_rejoin,
        'quiz_started': is_quiz_started,
        'current_score': previous_score
    })
    
    # If quiz is in progress, send current question to the rejoining player
    if is_quiz_started and quiz_state.get('current_question_data'):
        current_q = quiz_state.get('current_question_data')
        time_remaining = quiz_state.get('time_remaining', 30)
        print(f"[SocketIO] Sending current question to {username} (Q{current_q.get('index', 0) + 1}, {time_remaining}s left)")
        emit('new_question', current_q)
        # Also send reduced time so they know how much time is left
        emit('sync_timer', {'time_remaining': time_remaining})


@socketio.on('player_ready')
def handle_player_ready(data):
    """Handle player signaling they're ready to receive questions"""
    quiz_id = data.get('quiz_id')
    user_id = data.get('user_id')
    
    if not quiz_id or not user_id:
        return
    
    # Initialize set if needed
    if quiz_id not in live_ready_players:
        live_ready_players[quiz_id] = set()
    
    live_ready_players[quiz_id].add(user_id)
    print(f"[SocketIO] Player {user_id} ready for quiz {quiz_id}")
    
    # Emit ready count to all players
    room = f"quiz_{quiz_id}"
    total_players = len(live_players.get(quiz_id, {}))
    ready_count = len(live_ready_players.get(quiz_id, set()))
    
    socketio.emit('ready_count', {
        'ready': ready_count,
        'total': total_players
    }, room=room)

@socketio.on('leave_lobby')
def handle_leave_lobby(data):
    """Handle player leaving the lobby"""
    quiz_id = data.get('quiz_id')
    user_id = data.get('user_id')
    
    if quiz_id and user_id:
        room = f"quiz_{quiz_id}"
        leave_room(room)
        
        if quiz_id in live_players and user_id in live_players[quiz_id]:
            username = live_players[quiz_id][user_id].get('username', 'Unknown')
            del live_players[quiz_id][user_id]
            print(f"[SocketIO] {username} left lobby for quiz {quiz_id}")
            
            # Broadcast updated player list
            emit('player_list', {
                'players': [
                    {'user_id': uid, 'username': p['username']}
                    for uid, p in live_players.get(quiz_id, {}).items()
                ]
            }, room=room)

@socketio.on('kick_player')
def handle_kick_player(data):
    """Handle master kicking a player from the lobby"""
    quiz_id = data.get('quiz_id')
    master_id = data.get('master_id')
    target_user_id = data.get('target_user_id')
    
    if not quiz_id or not master_id or not target_user_id:
        emit('error', {'message': 'Missing data'})
        return
    
    # Verify requester is the master
    state = live_quiz_state.get(quiz_id, {})
    if state.get('master_id') != master_id:
        emit('error', {'message': 'Only the quiz master can kick players'})
        return
    
    room = f"quiz_{quiz_id}"
    
    # Find and remove the target player
    if quiz_id in live_players and target_user_id in live_players[quiz_id]:
        player_info = live_players[quiz_id][target_user_id]
        player_sid = player_info.get('sid')
        username = player_info.get('username', 'Unknown')
        
        # Remove from data structures
        del live_players[quiz_id][target_user_id]
        if quiz_id in live_scores and target_user_id in live_scores[quiz_id]:
            del live_scores[quiz_id][target_user_id]
        
        # Notify the kicked player
        if player_sid:
            socketio.emit('kicked', {'message': 'You have been removed from this quiz'}, room=player_sid)
        
        print(f"[SocketIO] {username} was kicked from quiz {quiz_id} by master")
        
        # Broadcast updated player list
        emit('player_list', {
            'players': [
                {'user_id': uid, 'username': p['username']}
                for uid, p in live_players.get(quiz_id, {}).items()
            ]
        }, room=room)
        
        emit('player_kicked', {'username': username}, room=room)

@socketio.on('start_quiz')
def handle_start_quiz(data):
    """Handle master starting the live quiz"""
    quiz_id = data.get('quiz_id')
    user_id = data.get('user_id')
    
    if not quiz_id or not user_id:
        emit('error', {'message': 'Missing data'})
        return
    
    # Verify user is the master
    state = live_quiz_state.get(quiz_id, {})
    if state.get('master_id') != user_id:
        emit('error', {'message': 'Only the quiz master can start the quiz'})
        return
    
    # Check if already started
    if state.get('started'):
        emit('error', {'message': 'Quiz already started'})
        return
    
    # Mark as started
    live_quiz_state[quiz_id]['started'] = True
    live_quiz_state[quiz_id]['current_question'] = 0
    
    room = f"quiz_{quiz_id}"
    print(f"[SocketIO] Quiz {quiz_id} started by master {user_id}")
    
    # Notify all players to redirect to live quiz page
    emit('quiz_started', {
        'quiz_id': quiz_id,
        'message': 'Quiz is starting!'
    }, room=room)
    
    # Start sending questions after a short delay (give time to redirect)
    socketio.start_background_task(send_questions_task, quiz_id)

def send_questions_task(quiz_id):
    """Background task to send questions one by one with timer"""
    import time
    
    _, quizzes_col, _ = get_collections()
    quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    
    if not quiz:
        print(f"[SocketIO] Quiz {quiz_id} not found")
        return
    
    questions = quiz.get('questions', [])
    room = f"quiz_{quiz_id}"
    
    # =========================================================
    # WAIT FOR PLAYERS TO BE READY (with timeout)
    # =========================================================
    max_wait = 30  # Maximum 30 seconds to wait for players
    waited = 0
    
    while waited < max_wait:
        total_players = len(live_players.get(quiz_id, {}))
        ready_players = len(live_ready_players.get(quiz_id, set()))
        
        print(f"[SocketIO] Quiz {quiz_id}: {ready_players}/{total_players} players ready")
        
        # Start when all players are ready, or at least 1 after 10s
        if ready_players >= total_players and total_players > 0:
            print(f"[SocketIO] All players ready, starting quiz {quiz_id}")
            break
        if waited >= 10 and ready_players >= 1:
            print(f"[SocketIO] Timeout, starting quiz {quiz_id} with {ready_players} ready players")
            break
            
        socketio.sleep(1)
        waited += 1
    
    # Notify all players that quiz is starting NOW
    socketio.emit('quiz_starting_now', {'countdown': 3}, room=room)
    socketio.sleep(3)  # 3-second countdown
    
    for idx, question in enumerate(questions):
        try:
            # Check if quiz was cancelled
            if quiz_id not in live_quiz_state or not live_quiz_state[quiz_id].get('started'):
                print(f"[SocketIO] Quiz {quiz_id} cancelled, breaking at question {idx}")
                break
            
            live_quiz_state[quiz_id]['current_question'] = idx
            
            # Get time for this specific question (default 30 seconds)
            time_for_question = question_time_limit(question)
            
            # Prepare question data (don't send the answer!)
            question_data = {
                'index': idx,
                'total': len(questions),
                'text': question['text'],
                'type': question['type'],
                'points': question.get('points', 1),
                'time_limit': time_for_question
            }
            
            # Add options for MCQ
            if question['type'] == 'mcq':
                question_data['options'] = question.get('options', [])
            
            # Store current question data for reconnecting players
            live_quiz_state[quiz_id]['current_question_data'] = question_data
            live_quiz_state[quiz_id]['time_remaining'] = time_for_question
            
            print(f"[SocketIO] Sending question {idx + 1}/{len(questions)} for quiz {quiz_id} ({time_for_question}s)")
            
            # Broadcast question to all players (wrap in try for socket safety)
            try:
                socketio.emit('new_question', question_data, room=room)
            except Exception as e:
                print(f"[SocketIO] Error emitting question: {e}")
            
            # Wait for this question's time limit (track remaining time for reconnecting players)
            for t in range(time_for_question, 0, -1):
                live_quiz_state[quiz_id]['time_remaining'] = t
                socketio.sleep(1)
            
            # Broadcast time up with correct answer revealed
            try:
                socketio.emit('question_time_up', {
                    'index': idx,
                    'correct_answer': question.get('answer'),
                    'question_type': question.get('type')
                }, room=room)
            except Exception as e:
                print(f"[SocketIO] Error emitting time_up: {e}")
            
            # Short pause between questions
            socketio.sleep(2)
            
        except Exception as e:
            print(f"[SocketIO] Error in question loop at {idx}: {e}")
            # Continue to next question instead of crashing
            continue
    
    # Quiz ended - mark as stopped first, then save results
    print(f"[SocketIO] Quiz {quiz_id} completed all {len(questions)} questions")
    if quiz_id in live_quiz_state:
        live_quiz_state[quiz_id]['started'] = False
    
    try:
        socketio.emit('quiz_ended', {'quiz_id': quiz_id}, room=room)
    except Exception as e:
        print(f"[SocketIO] Error emitting quiz_ended: {e}")
    print(f"[SocketIO] Quiz {quiz_id} ended")
    
    # Save results to MongoDB (this also cleans up state)
    save_live_quiz_results(quiz_id, quiz)

def save_live_quiz_results(quiz_id, quiz):
    """Save all player results from live quiz to MongoDB"""
    users_col, _, results_col = get_collections()
    
    scores = live_scores.get(quiz_id, {})
    players = live_players.get(quiz_id, {})
    
    if not scores:
        print(f"[SocketIO] No scores to save for quiz {quiz_id}")
        return
    
    # Calculate total possible points
    total_possible = sum(q.get('points', 1) for q in quiz.get('questions', []))
    
    saved_count = 0
    for user_id, score in scores.items():
        player_info = players.get(user_id, {})
        username = player_info.get('username', 'Unknown')
        
        # Calculate percentage
        percentage = round((score / total_possible * 100), 1) if total_possible > 0 else 0
        
        # Create result document (matching existing results structure)
        result_doc = {
            'quiz_id': ObjectId(quiz_id),
            'quiz_title': quiz.get('title', 'Unknown Quiz'),
            'student_id': ObjectId(user_id),
            'student_name': username,
            'score': score,
            'total_possible': total_possible,
            'percentage': percentage,
            'mode': 'live_arena',  # Mark as live arena result
            'date': datetime.now()
        }
        
        try:
            # Use upsert to prevent duplicates (same player, same quiz, same mode)
            results_col.update_one(
                {
                    'quiz_id': ObjectId(quiz_id),
                    'student_id': ObjectId(user_id),
                    'mode': 'live_arena'
                },
                {'$set': result_doc},
                upsert=True
            )
            saved_count += 1
            print(f"[SocketIO] Saved result for {username}: {score}/{total_possible} ({percentage}%)")
        except Exception as e:
            print(f"[SocketIO] Error saving result for {username}: {e}")
    
    print(f"[SocketIO] Saved {saved_count} results for quiz {quiz_id}")
    
    # Clean up in-memory state for this quiz
    if quiz_id in live_players:
        del live_players[quiz_id]
    if quiz_id in live_scores:
        del live_scores[quiz_id]
    if quiz_id in live_quiz_state:
        del live_quiz_state[quiz_id]
    if quiz_id in live_ready_players:
        del live_ready_players[quiz_id]

@socketio.on('submit_answer')
def handle_submit_answer(data):
    """Handle player submitting an answer"""
    quiz_id = data.get('quiz_id')
    user_id = data.get('user_id')
    question_index = data.get('question_index')
    answer = data.get('answer', '')
    
    if not all([quiz_id, user_id, question_index is not None]):
        emit('error', {'message': 'Missing data'})
        return
    
    # Get the quiz and question
    _, quizzes_col, _ = get_collections()
    quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    
    if not quiz:
        emit('error', {'message': 'Quiz not found'})
        return
    
    questions = quiz.get('questions', [])
    if question_index < 0 or question_index >= len(questions):
        emit('error', {'message': 'Invalid question index'})
        return
    
    question = questions[question_index]
    correct_answer = question.get('answer', '')
    q_type = question.get('type', 'mcq')
    points = question.get('points', 1)
    
    # Check correctness based on question type
    is_correct = False
    if q_type == 'tf':
        is_correct = str(correct_answer).strip().upper() == str(answer).strip().upper()
    elif q_type == 'mcq':
        is_correct = str(correct_answer).strip() == str(answer).strip()
    elif q_type == 'short':
        is_correct = str(answer).strip().lower() == str(correct_answer).strip().lower()
    
    # Update score
    if quiz_id not in live_scores:
        live_scores[quiz_id] = {}
    if user_id not in live_scores[quiz_id]:
        live_scores[quiz_id][user_id] = 0
    
    if is_correct:
        live_scores[quiz_id][user_id] += points
        print(f"[SocketIO] {user_id} answered correctly! +{points} points")
    else:
        print(f"[SocketIO] {user_id} answered incorrectly")
    
    room = f"quiz_{quiz_id}"
    
    # Send score update to the player who submitted
    emit('score_update', {
        'user_id': user_id,
        'score': live_scores[quiz_id][user_id],
        'correct': is_correct,
        'points_earned': points if is_correct else 0
    })
    
    # Broadcast live leaderboard to all players
    leaderboard = []
    for uid, score in sorted(live_scores.get(quiz_id, {}).items(), key=lambda x: x[1], reverse=True):
        player_info = live_players.get(quiz_id, {}).get(uid, {})
        leaderboard.append({
            'user_id': uid,
            'username': player_info.get('username', 'Unknown'),
            'score': score
        })
    
    socketio.emit('live_leaderboard', {
        'leaderboard': leaderboard[:10]  # Top 10
    }, room=room)

# =====================================================================
# HTTP ROUTES
# =====================================================================
@app.route('/')
def index():
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        role = request.form.get('role', '')

        if not email or not password or role not in ('student', 'master'):
            flash('Please enter an email, password, and valid role')
            return render_template('login.html')

        try:
            users, _, _ = get_collections()
            user_data = users.find_one({'email': email, 'role': role})
            if (
                user_data
                and user_data.get('password')
                and check_password_hash(user_data['password'], password)
            ):
                user = User(str(user_data['_id']), user_data['username'], user_data['role'])
                login_user(user)
                return redirect(url_for('dashboard'))
        except (PyMongoError, ValueError, KeyError, TypeError):
            app.logger.exception("Login database error")
            flash('Login is temporarily unavailable. Please try again.')
            return render_template('login.html')

        flash('Invalid credentials')
    return render_template('login.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        role = request.form.get('role', 'student')
        if role not in ['student', 'master']:
            role = 'student'

        if not username or not email or len(password) < 6:
            flash('Please enter a username, email, and password with at least 6 characters')
            return render_template('register.html')

        try:
            users, _, _ = get_collections()
            if users.find_one({'email': email}):
                flash('Email already exists')
                return render_template('register.html')
            if users.find_one({'username': username}):
                flash('Username already taken')
                return render_template('register.html')

            user_id = users.insert_one({
                'username': username,
                'email': email,
                'password': generate_password_hash(password),
                'role': role
            }).inserted_id
        except (PyMongoError, ValueError) as exc:
            app.logger.exception("Registration database error")
            flash('Registration is temporarily unavailable. Please try again.')
            return render_template('register.html')

        user = User(str(user_id), username, role)
        login_user(user)
        flash('Registration successful!')
        return redirect(url_for('dashboard'))
    return render_template('register.html')

@app.route('/dashboard')
@login_required
def dashboard():
    return render_template('dashboard.html', user=current_user)

@app.route('/docs')
@login_required
def user_docs():
    return render_template('user_docs.html', user=current_user)

@app.route('/create_quiz', methods=['GET', 'POST'])
@login_required
def create_quiz():
    if current_user.role != 'master':
        flash('Access denied')
        return redirect(url_for('dashboard'))

    _, quizzes, _ = get_collections()

    if request.method == 'POST':
        raw_questions = []
        for i in range(1, 51):
            q_text = request.form.get(f'q_text_{i}', '').strip()
            if not q_text:
                continue

            q_type = request.form.get(f'q_type_{i}', 'mcq')
            q_answer = request.form.get(f'q_answer_{i}', '').strip()
            try:
                q_points = int(request.form.get(f'q_points_{i}', 1))
            except (TypeError, ValueError):
                q_points = 1
            try:
                q_time = int(request.form.get(f'q_time_{i}', 30))
            except (TypeError, ValueError):
                q_time = 30
            question = {
                'type': q_type,
                'text': q_text,
                'answer': q_answer,
                'points': q_points,
                'time_limit_seconds': q_time
            }
            if q_type == 'mcq':
                question['options'] = [
                    request.form.get(f'option_{i}_{j}', '').strip()
                    for j in range(1, 5)
                    if request.form.get(f'option_{i}_{j}', '').strip()
                ]
            raw_questions.append(question)

        try:
            payload = normalize_quiz_payload({
                'title': request.form.get('title', ''),
                'subject': request.form.get('subject', ''),
                'duration_minutes': request.form.get('duration_minutes', request.form.get('duration', '')),
                'questions': raw_questions
            })
            quizzes.insert_one(quiz_document(payload, current_user.id))
            flash(f'Quiz "{payload["title"]}" created successfully!')
            return redirect(url_for('quizzes'))
        except ValueError as e:
            flash(str(e))
        except Exception as e:
            flash('Quiz creation failed – please try again')
            print(f"DB Error: {e}")

    return redirect(url_for('dashboard'))

@app.route('/import_quiz', methods=['GET', 'POST'])
@login_required
def import_quiz():
    if current_user.role != 'master':
        flash('Access denied')
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        raw_json = request.form.get('quiz_json', '')
        if 'quiz_file' in request.files and request.files['quiz_file'].filename:
            try:
                raw_json = request.files['quiz_file'].read().decode('utf-8')
            except (UnicodeDecodeError, OSError):
                flash('The JSON file must be valid UTF-8 text')
                return render_template('import_quiz.html')

        try:
            payload = normalize_quiz_payload(json.loads(raw_json))
        except json.JSONDecodeError:
            flash('Invalid JSON syntax')
            return render_template('import_quiz.html')
        except ValueError as e:
            flash(str(e))
            return render_template('import_quiz.html')

        if request.form.get('confirm') == '1':
            try:
                quizzes_col = get_collections()[1]
                quizzes_col.insert_one(quiz_document(payload, current_user.id))
                flash(f'Quiz "{payload["title"]}" imported successfully!')
                return redirect(url_for('quizzes'))
            except Exception as e:
                flash('Quiz import failed – please try again')
                print(f'DB Error: {e}')
                return render_template('import_quiz.html', payload=payload,
                                       quiz_json=json.dumps(payload))

        return render_template('import_quiz.html', payload=payload,
                               quiz_json=json.dumps(payload))

    return render_template('import_quiz.html')

@app.route('/export_quiz/<quiz_id>')
@login_required
def export_quiz(quiz_id):
    _, quizzes_col, _ = get_collections()
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    except Exception:
        flash('Invalid quiz ID')
        return redirect(url_for('quizzes'))
    if not quiz:
        flash('Quiz not found')
        return redirect(url_for('quizzes'))
    if current_user.role != 'master' or str(quiz.get('createdBy')) != current_user.id:
        flash('Access denied')
        return redirect(url_for('quizzes'))

    payload = {
        'title': quiz.get('title', ''),
        'subject': quiz.get('subject', ''),
        'duration_minutes': quiz_duration_minutes(quiz),
        'questions': []
    }
    for question in quiz.get('questions', []):
        exported = {
            'type': question.get('type', ''),
            'text': question.get('text', ''),
            'answer': question.get('answer', ''),
            'points': question.get('points', 1),
            'time_limit_seconds': question_time_limit(question)
        }
        if exported['type'] == 'mcq':
            exported['options'] = question.get('options', [])
        payload['questions'].append(exported)

    response = app.response_class(
        json.dumps(payload, indent=2),
        mimetype='application/json'
    )
    response.headers['Content-Disposition'] = 'attachment; filename="quiz.json"'
    return response

@app.route('/quizzes')
@login_required
def quizzes():
    _, quizzes_col, _ = get_collections()
    if current_user.role == 'master':
        quiz_list = list(quizzes_col.find({'createdBy': ObjectId(current_user.id)}).sort('date', -1))
    else:
        quiz_list = list(quizzes_col.find({}).sort('date', -1))
    
    for quiz in quiz_list:
        quiz['_id'] = str(quiz['_id'])
        
    return render_template('quizzes.html', quizzes=quiz_list, user=current_user)

# =====================================================================
# LIVE QUIZ ARENA ROUTES
# =====================================================================
@app.route('/lobby/<quiz_id>')
@login_required
def lobby(quiz_id):
    """Live quiz lobby - master can start, students can join"""
    _, quizzes_col, _ = get_collections()
    
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    except:
        flash('Invalid quiz ID')
        return redirect(url_for('quizzes'))
    
    if not quiz:
        flash('Quiz not found')
        return redirect(url_for('quizzes'))
    
    # Check if user is the master (creator) of this quiz
    is_master = str(quiz.get('createdBy')) == current_user.id
    
    # Initialize quiz state if not exists
    if quiz_id not in live_quiz_state:
        live_quiz_state[quiz_id] = {
            'started': False,
            'current_question': 0,
            'master_id': str(quiz.get('createdBy'))
        }
    
    quiz['_id'] = str(quiz['_id'])
    
    return render_template('lobby.html', 
                           quiz=quiz, 
                           user=current_user, 
                           is_master=is_master,
                           quiz_state=live_quiz_state.get(quiz_id, {}))

@app.route('/live_quiz/<quiz_id>')
@login_required
def live_quiz(quiz_id):
    """Live quiz gameplay page - receives real-time questions"""
    _, quizzes_col, _ = get_collections()
    
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    except:
        flash('Invalid quiz ID')
        return redirect(url_for('quizzes'))
    
    if not quiz:
        flash('Quiz not found')
        return redirect(url_for('quizzes'))
    
    # Check if quiz has started
    state = live_quiz_state.get(quiz_id, {})
    if not state.get('started'):
        flash('This quiz has not started yet')
        return redirect(url_for('lobby', quiz_id=quiz_id))
    
    is_master = str(quiz.get('createdBy')) == current_user.id
    quiz['_id'] = str(quiz['_id'])
    
    return render_template('live_quiz.html', 
                           quiz=quiz, 
                           user=current_user, 
                           is_master=is_master)

@app.route('/arena_standings/<quiz_id>')
@login_required
def arena_standings(quiz_id):
    """Final standings/podium page after live quiz ends"""
    _, quizzes_col, results_col = get_collections()
    
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    except:
        flash('Invalid quiz ID')
        return redirect(url_for('quizzes'))
    
    if not quiz:
        flash('Quiz not found')
        return redirect(url_for('quizzes'))
    
    # Get all results for this quiz from live arena
    results = list(results_col.find({
        'quiz_id': ObjectId(quiz_id),
        'mode': 'live_arena'
    }).sort('score', -1))
    
    # Deduplicate: keep only highest score per player
    seen_players = set()
    unique_results = []
    for res in results:
        player_id = str(res.get('student_id', ''))
        if player_id not in seen_players:
            seen_players.add(player_id)
            unique_results.append(res)
    results = unique_results
    
    # Calculate total possible
    total_possible = sum(q.get('points', 1) for q in quiz.get('questions', []))
    
    # Prepare standings data
    standings = []
    for idx, res in enumerate(results):
        standings.append({
            'rank': idx + 1,
            'username': res.get('student_name', 'Unknown'),
            'score': res.get('score', 0),
            'total_possible': total_possible,
            'percentage': res.get('percentage', 0),
            'user_id': str(res.get('student_id', ''))
        })
    
    # Get top 3 for podium
    podium = standings[:3] if len(standings) >= 3 else standings
    
    is_master = str(quiz.get('createdBy')) == current_user.id
    quiz['_id'] = str(quiz['_id'])
    
    return render_template('arena_standings.html',
                           quiz=quiz,
                           podium=podium,
                           standings=standings,
                           user=current_user,
                           is_master=is_master)

@app.route('/arena_history')
@login_required
def arena_history():
    """Show history of all arena sessions"""
    _, quizzes_col, results_col = get_collections()
    
    # Get unique quiz IDs from live arena results
    pipeline = [
        {'$match': {'mode': 'live_arena'}},
        {'$group': {
            '_id': '$quiz_id',
            'sessions': {'$push': {
                'student_name': '$student_name',
                'score': '$score',
                'percentage': '$percentage',
                'date': '$date'
            }},
            'player_count': {'$sum': 1},
            'avg_score': {'$avg': '$percentage'},
            'last_played': {'$max': '$date'}
        }},
        {'$sort': {'last_played': -1}},
        {'$limit': 50}
    ]
    
    arena_sessions = list(results_col.aggregate(pipeline))
    
    # Enrich with quiz details
    for session in arena_sessions:
        quiz = quizzes_col.find_one({'_id': session['_id']})
        if quiz:
            session['quiz_title'] = quiz.get('title', 'Unknown Quiz')
            session['quiz_subject'] = quiz.get('subject', 'N/A')
            session['question_count'] = len(quiz.get('questions', []))
            if current_user.role == 'master':
                # Masters see all sessions for their quizzes
                session['can_view'] = str(quiz.get('createdBy')) == current_user.id
            else:
                # Students see sessions they participated in
                session['can_view'] = any(
                    s.get('student_name') == current_user.username 
                    for s in session.get('sessions', [])
                )
        else:
            session['quiz_title'] = 'Deleted Quiz'
            session['quiz_subject'] = 'N/A'
            session['question_count'] = 0
            session['can_view'] = False
        
        session['_id'] = str(session['_id'])
    
    # Filter to only show relevant sessions
    arena_sessions = [s for s in arena_sessions if s.get('can_view', False)]
    
    return render_template('arena_history.html',
                           sessions=arena_sessions,
                           user=current_user)

@app.route('/take_quiz/<quiz_id>')
@login_required
def take_quiz(quiz_id):
    if current_user.role != 'student':
        flash('Access denied')
        return redirect(url_for('dashboard'))

    _, quizzes_col, _ = get_collections()
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    except:
        flash('Invalid quiz ID')
        return redirect(url_for('quizzes'))

    if not quiz:
        flash('Quiz not found')
        return redirect(url_for('quizzes'))

    quiz['duration'] = quiz_duration_minutes(quiz)
    quiz['duration_seconds'] = quiz_duration_minutes(quiz) * 60
    quiz['_id'] = str(quiz['_id'])
    return render_template('take_quiz.html', quiz=quiz)

@app.route('/submit_quiz/<quiz_id>', methods=['POST'])
@login_required
def submit_quiz(quiz_id):
    if current_user.role != 'student':
        return redirect(url_for('dashboard'))

    _, quizzes_col, results_col = get_collections()
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id)})
    except:
        return redirect(url_for('quizzes'))

    if not quiz:
        flash('Quiz not found')
        return redirect(url_for('quizzes'))

    answers = {}
    for i, q in enumerate(quiz['questions']):
        q_key = f"q_{i+1}"
        ans = request.form.get(q_key, '').strip()
        answers[q_key] = ans

    score = 0
    total = sum(q['points'] for q in quiz['questions'])
    scored_answers = []
    
    for i, q in enumerate(quiz['questions']):
        q_key = f"q_{i+1}"
        ans = answers.get(q_key, '')
        
        correct = False
        if q['type'] == 'tf':
            correct = str(q['answer']).strip().upper() == str(ans).strip().upper()
        elif q['type'] == 'mcq':
            correct = str(q['answer']).strip() == str(ans).strip()
        elif q['type'] == 'short':
            correct = ans.lower() == q['answer'].lower()
            
        if correct:
            score += q['points']
            
        scored_answers.append({
            'question': q['text'],
            'student_answer': ans,
            'correct_answer': q['answer'],
            'correct': correct,
            'type': q['type'],
            'points': q['points']
        })

    percentage = round((score / total * 100), 2) if total > 0 else 0

    results_col.insert_one({
        'user': ObjectId(current_user.id),
        'username': current_user.username,
        'quiz': ObjectId(quiz_id),
        'answers': scored_answers,
        'score': score,
        'total': total,
        'percentage': percentage,
        'date': datetime.now()
    })

    return render_template('results.html', score=score, total=total, percentage=percentage,
                           answers=scored_answers, quiz_title=quiz['title'])

@app.route('/my_results')
@login_required
def my_results():
    users, quizzes_col, results_col = get_collections()

    if current_user.role == 'student':
        # Find results for both solo quiz ('user') and live arena ('student_id')
        raw_results = list(results_col.find({
            '$or': [
                {'user': ObjectId(current_user.id)},
                {'student_id': ObjectId(current_user.id)}
            ]
        }).sort('date', -1))
    else:
        raw_results = list(results_col.find({}).sort('date', -1))

    enriched_results = []
    for res in raw_results:
        # Handle both field naming conventions
        quiz_id_field = res.get('quiz') or res.get('quiz_id')
        user_id_field = res.get('user') or res.get('student_id')
        
        quiz = quizzes_col.find_one({'_id': quiz_id_field}) if quiz_id_field else None
        student = users.find_one({'_id': user_id_field}) if user_id_field else None

        # Get student name from result (live arena) or from user lookup
        student_name = res.get('student_name') or (student['username'] if student else 'Unknown')
        
        # Get total from result - handle both 'total' and 'total_possible'
        total = res.get('total') or res.get('total_possible', 0)
        
        # Get mode (solo or live_arena)
        mode = res.get('mode', 'solo')

        enriched_results.append({
            '_id': str(res['_id']),
            'score': res['score'],
            'total': total,
            'percentage': res.get('percentage', 0),
            'date': res['date'],
            'quiz_title': res.get('quiz_title') or (quiz['title'] if quiz else 'Deleted Quiz'),
            'quiz_subject': quiz['subject'] if quiz else '',
            'student_name': student_name,
            'mode': mode
        })

    return render_template('my_results.html', results=enriched_results, user=current_user)

@app.route('/leaderboard')
@login_required
def leaderboard():
    users, _, results_col = get_collections()

    pipeline = [
        {'$match': {'score': {'$exists': True}}},
        {'$group': {
            '_id': '$user',
            'totalScore': {'$sum': '$score'}
        }},
        {'$sort': {'totalScore': -1}},
        {'$limit': 10}
    ]
    
    try:
        agg_results = list(results_col.aggregate(pipeline))
    except Exception as e:
        print(f"Aggregation Error: {e}")
        agg_results = []

    top_users = []
    for agg in agg_results:
        uid = agg['_id']
        username = 'Unknown Student'
        if uid:
            try:
                u = users.find_one({'_id': ObjectId(uid)})
                if u: 
                    username = u.get('username', 'Unknown')
            except:
                pass
        
        top_users.append({
            'username': username,
            'score': agg['totalScore']
        })
        
    return render_template('leaderboard.html', leaderboard=top_users)

@app.route('/edit_quiz/<quiz_id>', methods=['GET', 'POST'])
@login_required
def edit_quiz(quiz_id):
    if current_user.role != 'master':
        flash('Access denied')
        return redirect(url_for('dashboard'))

    _, quizzes_col, _ = get_collections()
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id), 'createdBy': ObjectId(current_user.id)})
    except:
        flash('Invalid Quiz ID')
        return redirect(url_for('quizzes'))
        
    if not quiz:
        flash('Quiz not found or access denied')
        return redirect(url_for('quizzes'))

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        subject = request.form.get('subject', '').strip()
        try:
            duration = int(request.form.get('duration_minutes', request.form.get('duration', 0)))
        except (TypeError, ValueError):
            flash('Invalid duration')
            return render_template('edit_quiz.html', quiz=quiz)

        if not title or not subject or duration <= 0:
            flash('Please fill title, subject, and valid duration')
            return render_template('edit_quiz.html', quiz=quiz)

        raw_questions = []
        for i in range(1, 51):
            q_text = request.form.get(f'q_text_{i}', '').strip()
            if not q_text:
                continue

            q_type = request.form.get(f'q_type_{i}', 'mcq')
            q_answer = request.form.get(f'q_answer_{i}', '').strip()
            try:
                q_points = int(request.form.get(f'q_points_{i}', 1))
            except (TypeError, ValueError):
                q_points = 1
            try:
                q_time = int(request.form.get(f'q_time_{i}', 30))
            except (TypeError, ValueError):
                q_time = 30
            q = {
                'type': q_type,
                'text': q_text,
                'answer': q_answer,
                'points': q_points,
                'time_limit_seconds': q_time
            }

            if q_type == 'mcq':
                options = []
                for j in range(1, 5):
                    opt = request.form.get(f'option_{i}_{j}', '').strip()
                    if opt:
                        options.append(opt)
                q['options'] = options
            raw_questions.append(q)

        try:
            payload = normalize_quiz_payload({
                'title': title,
                'subject': subject,
                'duration_minutes': duration,
                'questions': raw_questions
            })
            quizzes_col.update_one(
                {'_id': ObjectId(quiz_id)},
                {'$set': {
                    **payload,
                    'duration': payload['duration_minutes'],
                    'date': datetime.now()
                }}
            )
            flash('Quiz updated successfully!')
            return redirect(url_for('quizzes'))
        except Exception as e:
            flash('Update failed – please try again')
            print(f"DB Error: {e}")

    quiz['_id'] = str(quiz['_id'])
    return render_template('edit_quiz.html', quiz=quiz)

@app.route('/delete_quiz/<quiz_id>', methods=['GET', 'POST'])
@login_required
def delete_quiz(quiz_id):
    if current_user.role != 'master':
        flash('Access denied')
        return redirect(url_for('dashboard'))

    _, quizzes_col, _ = get_collections()
    try:
        quiz = quizzes_col.find_one({'_id': ObjectId(quiz_id), 'createdBy': ObjectId(current_user.id)})
    except:
        return redirect(url_for('quizzes'))
        
    if quiz:
        quizzes_col.delete_one({'_id': ObjectId(quiz_id)})
        flash('Quiz deleted successfully!')
    return redirect(url_for('quizzes'))

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

# =====================================================================
# RUN WITH SOCKETIO (eventlet backend)
# =====================================================================
if __name__ == '__main__':
    print("[FLUX] Starting server with eventlet backend...")
    socketio.run(app, debug=False, host='0.0.0.0', port=int(os.getenv('PORT', 5000)))
