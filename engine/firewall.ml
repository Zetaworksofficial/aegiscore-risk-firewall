(*
   AegisCore :: aegis_firewall
   ---------------------------------------------------------------------------
   Pre-trade risk firewall and kill-switch engine.

   Constraints honoured:
     * OCaml Standard Library only (zero opam dependencies) - compiles on
       Windows with ocamlopt.exe / ocamlc.exe out of the box.
     * Hand-rolled JSON parser + serializer (no yojson).
     * Newline-delimited JSON over stdin/stdout, one response per request.
     * The entire risk state lives in this process for the whole session.

   Protocol (see PROTOCOL.md / README.md):
     {"op":"init",  "nav":1000000, "config":{...}}
     {"op":"tick",  "price":412.55}
     {"op":"order", "order_id":"A-1042", "side":"BUY", "qty":120,
                    "price":412.50, "type":"LIMIT"}
     {"op":"config","config":{"max_leverage":2.5}}
     {"op":"reset"}
     {"op":"status"}
     {"op":"ping"}
     {"op":"shutdown"}
*)

(* =========================================================================
   1. Minimal JSON codec (stdlib only)
   ========================================================================= *)

type json =
  | JNull
  | JBool of bool
  | JNum of float
  | JStr of string
  | JList of json list
  | JObj of (string * json) list

exception Parse_error of string

let json_error msg = raise (Parse_error msg)

let is_integral f = f = floor f && abs_float f < 1e15

let num_to_string f =
  if f <> f then "0"                                   (* NaN *)
  else if f = infinity then "1e308"
  else if f = neg_infinity then "-1e308"
  else if is_integral f then Printf.sprintf "%.0f" f
  else Printf.sprintf "%.10g" f

let escape_into buf s =
  String.iter
    (fun c ->
      match c with
      | '"' -> Buffer.add_string buf "\\\""
      | '\\' -> Buffer.add_string buf "\\\\"
      | '\n' -> Buffer.add_string buf "\\n"
      | '\r' -> Buffer.add_string buf "\\r"
      | '\t' -> Buffer.add_string buf "\\t"
      | c when Char.code c < 0x20 ->
          Buffer.add_string buf (Printf.sprintf "\\u%04x" (Char.code c))
      | c -> Buffer.add_char buf c)
    s

let rec to_string (j : json) : string =
  match j with
  | JNull -> "null"
  | JBool b -> if b then "true" else "false"
  | JNum f -> num_to_string f
  | JStr s ->
      let b = Buffer.create (String.length s + 8) in
      Buffer.add_char b '"';
      escape_into b s;
      Buffer.add_char b '"';
      Buffer.contents b
  | JList xs -> "[" ^ String.concat "," (List.map to_string xs) ^ "]"
  | JObj kvs ->
      let b = Buffer.create 64 in
      Buffer.add_char b '{';
      List.iteri
        (fun i (k, v) ->
          if i > 0 then Buffer.add_char b ',';
          Buffer.add_char b '"';
          escape_into b k;
          Buffer.add_string b "\":";
          Buffer.add_string b (to_string v))
        kvs;
      Buffer.add_char b '}';
      Buffer.contents b

type cursor = { src : string; mutable pos : int }

let cd_len c = String.length c.src

let cd_peek c = if c.pos < cd_len c then Some c.src.[c.pos] else None

let cd_skip_ws c =
  let go = ref true in
  while !go do
    if c.pos >= cd_len c then go := false
    else
      match c.src.[c.pos] with
      | ' ' | '\t' | '\n' | '\r' -> c.pos <- c.pos + 1
      | _ -> go := false
  done

let cd_expect c ch =
  cd_skip_ws c;
  if c.pos >= cd_len c || c.src.[c.pos] <> ch then
    json_error (Printf.sprintf "expected '%c' at offset %d" ch c.pos);
  c.pos <- c.pos + 1

let cd_starts_with c lit =
  let n = String.length lit in
  c.pos + n <= cd_len c && String.sub c.src c.pos n = lit

let cd_parse_string c =
  cd_expect c '"';
  let b = Buffer.create 16 in
  let fin = ref false in
  while not !fin do
    if c.pos >= cd_len c then json_error "unterminated string";
    let ch = c.src.[c.pos] in
    if ch = '"' then (
      c.pos <- c.pos + 1;
      fin := true)
    else if ch = '\\' then (
      c.pos <- c.pos + 1;
      if c.pos >= cd_len c then json_error "dangling escape";
      let e = c.src.[c.pos] in
      c.pos <- c.pos + 1;
      match e with
      | '"' -> Buffer.add_char b '"'
      | '\\' -> Buffer.add_char b '\\'
      | '/' -> Buffer.add_char b '/'
      | 'b' -> Buffer.add_char b '\b'
      | 'f' -> Buffer.add_char b '\012'
      | 'n' -> Buffer.add_char b '\n'
      | 'r' -> Buffer.add_char b '\r'
      | 't' -> Buffer.add_char b '\t'
      | 'u' ->
          if c.pos + 4 > cd_len c then json_error "truncated \\u escape";
          let hex = String.sub c.src c.pos 4 in
          c.pos <- c.pos + 4;
          let code =
            try int_of_string ("0x" ^ hex)
            with _ -> json_error "invalid \\u escape"
          in
          if code < 0x80 then Buffer.add_char b (Char.chr code)
          else if code < 0x800 then (
            Buffer.add_char b (Char.chr (0xC0 lor (code lsr 6)));
            Buffer.add_char b (Char.chr (0x80 lor (code land 0x3F))))
          else (
            Buffer.add_char b (Char.chr (0xE0 lor (code lsr 12)));
            Buffer.add_char b (Char.chr (0x80 lor ((code lsr 6) land 0x3F)));
            Buffer.add_char b (Char.chr (0x80 lor (code land 0x3F))))
      | _ -> json_error "unknown escape sequence")
    else (
      Buffer.add_char b ch;
      c.pos <- c.pos + 1)
  done;
  Buffer.contents b

let cd_parse_number c =
  let start = c.pos in
  let is_num_char ch =
    (ch >= '0' && ch <= '9')
    || ch = '-' || ch = '+' || ch = '.' || ch = 'e' || ch = 'E'
  in
  while c.pos < cd_len c && is_num_char c.src.[c.pos] do
    c.pos <- c.pos + 1
  done;
  if c.pos = start then json_error "expected a number";
  let raw = String.sub c.src start (c.pos - start) in
  match float_of_string_opt raw with
  | Some f -> JNum f
  | None -> json_error ("invalid number: " ^ raw)

let rec cd_parse_value c =
  cd_skip_ws c;
  if c.pos >= cd_len c then json_error "unexpected end of input";
  match c.src.[c.pos] with
  | '{' ->
      c.pos <- c.pos + 1;
      cd_skip_ws c;
      if c.pos < cd_len c && c.src.[c.pos] = '}' then (
        c.pos <- c.pos + 1;
        JObj [])
      else (
        let kvs = ref [] in
        let fin = ref false in
        while not !fin do
          cd_skip_ws c;
          if c.pos >= cd_len c || c.src.[c.pos] <> '"' then
            json_error "expected object key";
          let k = cd_parse_string c in
          cd_expect c ':';
          let v = cd_parse_value c in
          kvs := (k, v) :: !kvs;
          cd_skip_ws c;
          if c.pos < cd_len c && c.src.[c.pos] = ',' then c.pos <- c.pos + 1
          else if c.pos < cd_len c && c.src.[c.pos] = '}' then (
            c.pos <- c.pos + 1;
            fin := true)
          else json_error "expected ',' or '}'"
        done;
        JObj (List.rev !kvs))
  | '[' ->
      c.pos <- c.pos + 1;
      cd_skip_ws c;
      if c.pos < cd_len c && c.src.[c.pos] = ']' then (
        c.pos <- c.pos + 1;
        JList [])
      else (
        let items = ref [] in
        let fin = ref false in
        while not !fin do
          let v = cd_parse_value c in
          items := v :: !items;
          cd_skip_ws c;
          if c.pos < cd_len c && c.src.[c.pos] = ',' then c.pos <- c.pos + 1
          else if c.pos < cd_len c && c.src.[c.pos] = ']' then (
            c.pos <- c.pos + 1;
            fin := true)
          else json_error "expected ',' or ']'"
        done;
        JList (List.rev !items))
  | '"' -> JStr (cd_parse_string c)
  | 't' ->
      if cd_starts_with c "true" then (
        c.pos <- c.pos + 4;
        JBool true)
      else json_error "invalid literal"
  | 'f' ->
      if cd_starts_with c "false" then (
        c.pos <- c.pos + 5;
        JBool false)
      else json_error "invalid literal"
  | 'n' ->
      if cd_starts_with c "null" then (
        c.pos <- c.pos + 4;
        JNull)
      else json_error "invalid literal"
  | _ -> cd_parse_number c

let json_of_string s =
  let c = { src = s; pos = 0 } in
  let v = cd_parse_value c in
  cd_skip_ws c;
  if c.pos <> cd_len c then json_error "trailing characters after JSON value";
  v

(* ---------- accessors ---------- *)

let key_opt k (j : json) =
  match j with
  | JObj kvs ->
      let rec go = function
        | [] -> None
        | (k', v) :: tl -> if k' = k then Some v else go tl
      in
      go kvs
  | _ -> None

let num_opt k j =
  match key_opt k j with Some (JNum f) -> Some f | _ -> None

let str_opt k j =
  match key_opt k j with Some (JStr s) -> Some s | _ -> None

let num_or k d j = match num_opt k j with Some f -> f | None -> d

let int_or k d j =
  match num_opt k j with Some f -> int_of_float f | None -> d

let str_or k d j = match str_opt k j with Some s -> s | None -> d

(* =========================================================================
   2. Domain model - algebraic data types
   ========================================================================= *)

type side = Buy | Sell
type order_kind = Market | Limit

type regime =
  | Calm
  | Volatile
  | FlashCrash
  | Recovery

type halt_reason =
  | DrawdownCircuitBreaker
  | LossStreakCircuitBreaker
  | OperatorKill

type violation_reason =
  | NotionalCapExceeded of { pct_nav : float; cap_pct : float; notional : float }
  | FatFingerDeviation of {
      price : float;
      mark : float;
      deviation_pct : float;
      band_pct : float;
    }
  | LeverageLimitBreached of { projected : float; limit : float }
  | RateLimitExceeded of { count : int; limit : int; window : int }
  | MaxDrawdownBreached of { drawdown_pct : float; limit_pct : float }
  | ConsecutiveLossLimitBreached of { losses : int; limit : int }
  | CircuitBreakerActive of halt_reason
  | InvalidOrder of string

type fill = {
  order_id : string;
  fill_side : side;
  fill_qty : float;
  fill_price : float;
  notional : float;
  realized_pnl : float;
  fee : float;
}

type decision =
  | Approved of fill
  | Blocked of violation_reason
  | Halted of halt_reason

type config = {
  max_order_pct : float;       (* single-order notional cap, % of NAV   *)
  max_deviation_pct : float;   (* fat-finger band around mark, %        *)
  max_leverage : float;        (* gross exposure / equity               *)
  max_drawdown_pct : float;    (* peak-to-trough kill-switch threshold  *)
  max_consecutive_losses : int;
  rate_limit : int;            (* max orders inside rate_window ticks   *)
  rate_window : int;
  fee_bps : float;
}

type position = { pos_qty : float; pos_avg : float }

type state = {
  mutable cfg : config;
  mutable tick : int;
  mutable mark : float;
  mutable position : position;
  mutable initial_nav : float;
  mutable realized : float;
  mutable peak_equity : float;
  mutable consecutive_losses : int;
  mutable wins : int;
  mutable losses : int;
  mutable order_ticks : int list;
  mutable halted : halt_reason option;
  mutable approved : int;
  mutable blocked : int;
  mutable halted_rejects : int;
  mutable resets : int;
  mutable prices : float list;    (* most recent first, capped       *)
  mutable prev_regime : regime;
}

let default_config =
  {
    max_order_pct = 5.0;
    max_deviation_pct = 2.5;
    max_leverage = 3.0;
    max_drawdown_pct = 10.0;
    max_consecutive_losses = 6;
    rate_limit = 6;
    rate_window = 20;
    fee_bps = 1.0;
  }

let make_state ?(cfg = default_config) ~nav () =
  {
    cfg;
    tick = 0;
    mark = 0.0;
    position = { pos_qty = 0.0; pos_avg = 0.0 };
    initial_nav = nav;
    realized = 0.0;
    peak_equity = nav;
    consecutive_losses = 0;
    wins = 0;
    losses = 0;
    order_ticks = [];
    halted = None;
    approved = 0;
    blocked = 0;
    halted_rejects = 0;
    resets = 0;
    prices = [];
    prev_regime = Calm;
  }

(* =========================================================================
   3. Risk arithmetic
   ========================================================================= *)

let equity st = st.initial_nav +. st.realized +. (st.position.pos_qty *. (st.mark -. st.position.pos_avg))

let gross_exposure st = abs_float st.position.pos_qty *. st.mark

let net_exposure st = st.position.pos_qty *. st.mark

let leverage st =
  let eq = equity st in
  if eq <= 1.0 then if gross_exposure st > 0.0 then 999.0 else 0.0
  else gross_exposure st /. eq

let drawdown_pct st =
  let eq = equity st in
  if st.peak_equity <= 0.0 then 0.0
  else
    let dd = (st.peak_equity -. eq) /. st.peak_equity *. 100.0 in
    if dd < 0.0 then 0.0 else dd

let show_regime = function
  | Calm -> "CALM"
  | Volatile -> "VOLATILE"
  | FlashCrash -> "FLASH_CRASH"
  | Recovery -> "RECOVERY"

let show_halt = function
  | DrawdownCircuitBreaker -> "DrawdownCircuitBreaker"
  | LossStreakCircuitBreaker -> "LossStreakCircuitBreaker"
  | OperatorKill -> "OperatorKill"

let violation_tag = function
  | NotionalCapExceeded _ -> "NotionalCapExceeded"
  | FatFingerDeviation _ -> "FatFingerDeviation"
  | LeverageLimitBreached _ -> "LeverageLimitBreached"
  | RateLimitExceeded _ -> "RateLimitExceeded"
  | MaxDrawdownBreached _ -> "MaxDrawdownBreached"
  | ConsecutiveLossLimitBreached _ -> "ConsecutiveLossLimitBreached"
  | CircuitBreakerActive _ -> "CircuitBreakerActive"
  | InvalidOrder _ -> "InvalidOrder"

let show_violation (v : violation_reason) =
  match v with
  | NotionalCapExceeded r ->
      Printf.sprintf "NotionalCapExceeded(%.2f%% NAV > %.2f%%)" r.pct_nav r.cap_pct
  | FatFingerDeviation r ->
      Printf.sprintf "FatFingerDeviation(%.2f%% > %.2f%%)" r.deviation_pct r.band_pct
  | LeverageLimitBreached r ->
      Printf.sprintf "LeverageLimitBreached(%.2fx > %.2fx)" r.projected r.limit
  | RateLimitExceeded r ->
      Printf.sprintf "RateLimitExceeded(%d orders / %d ticks > %d)" r.count r.window r.limit
  | MaxDrawdownBreached r ->
      Printf.sprintf "MaxDrawdownBreached(%.2f%% > %.2f%%)" r.drawdown_pct r.limit_pct
  | ConsecutiveLossLimitBreached r ->
      Printf.sprintf "ConsecutiveLossLimitBreached(%d >= %d)" r.losses r.limit
  | CircuitBreakerActive h ->
      Printf.sprintf "CircuitBreakerActive(%s)" (show_halt h)
  | InvalidOrder msg -> Printf.sprintf "InvalidOrder(\"%s\")" msg

let show_side = function Buy -> "BUY" | Sell -> "SELL"

let show_decision = function
  | Approved f ->
      Printf.sprintf "Fill(%s %.4g @ %.2f)" (show_side f.fill_side) f.fill_qty
        f.fill_price
  | Blocked v -> show_violation v
  | Halted h -> Printf.sprintf "CircuitBreakerActive(%s)" (show_halt h)

(* Realised volatility (bps) and short-window momentum drive the regime ADT. *)
let classify_regime st =
  let recent = match st.prices with x :: _ -> x | [] -> st.mark in
  let momentum =
    match List.nth_opt st.prices 5 with
    | Some p when p > 0.0 -> (recent -. p) /. p
    | _ -> 0.0
  in
  let window = List.filteri (fun i _ -> i < 21) st.prices in
  let diffs = ref [] in
  let rec pair = function
    | a :: (b :: _ as tl) ->
        if a > 0.0 && b > 0.0 then diffs := log (a /. b) *. 10000.0 :: !diffs;
        pair tl
    | _ -> ()
  in
  pair window;
  let ds = !diffs in
  let n = float_of_int (List.length ds) in
  let mean = if n = 0.0 then 0.0 else List.fold_left ( +. ) 0.0 ds /. n in
  let var =
    if n = 0.0 then 0.0
    else List.fold_left (fun acc d -> acc +. ((d -. mean) *. (d -. mean))) 0.0 ds /. n
  in
  let vol_bps = sqrt var in
  if momentum <= -0.015 then FlashCrash
  else if vol_bps > 45.0 then Volatile
  else if (match st.prev_regime with FlashCrash -> true | _ -> false) && momentum > 0.004 then Recovery
  else Calm

(* =========================================================================
   4. State-machine transitions
   ========================================================================= *)

let trip st reason =
  match st.halted with
  | Some _ -> ()
  | None -> st.halted <- Some reason

let maybe_trip st =
  match st.halted with
  | Some _ -> ()                       (* kill-switch is sticky until reset *)
  | None ->
      if drawdown_pct st >= st.cfg.max_drawdown_pct then
        trip st DrawdownCircuitBreaker
      else if st.consecutive_losses >= st.cfg.max_consecutive_losses then
        trip st LossStreakCircuitBreaker

let on_tick st price =
  st.tick <- st.tick + 1;
  st.mark <- price;
  st.prices <- (price :: st.prices) |> List.filteri (fun i _ -> i < 32);
  let eq = equity st in
  if eq > st.peak_equity then st.peak_equity <- eq;
  st.order_ticks <-
    List.filter (fun t -> t > st.tick - st.cfg.rate_window) st.order_ticks;
  st.prev_regime <- classify_regime st;
  maybe_trip st

(* Operator reset: clears the halt, the loss streak and the rate bucket, and
   rebases the drawdown high-water mark so a fresh risk budget is granted. *)
let reset_kill_switch st =
  st.halted <- None;
  st.consecutive_losses <- 0;
  st.order_ticks <- [];
  st.resets <- st.resets + 1;
  st.peak_equity <- equity st

let apply_fill st (ord_id : string) (side : side) (qty : float) (exec_price : float) =
  let signed = if side = Buy then qty else -. qty in
  let old_qty = st.position.pos_qty in
  let old_avg = st.position.pos_avg in
  let same_dir = old_qty = 0.0 || old_qty > 0.0 = (signed > 0.0) in
  let closing = if same_dir then 0.0 else min (abs_float old_qty) (abs_float signed) in
  let dir = if old_qty >= 0.0 then 1.0 else -1.0 in
  let gross_realized = closing *. (exec_price -. old_avg) *. dir in
  let fee = abs_float signed *. exec_price *. st.cfg.fee_bps /. 10000.0 in
  let new_qty = old_qty +. signed in
  let new_avg =
    if new_qty = 0.0 then 0.0
    else if old_qty = 0.0 then exec_price
    else if old_qty > 0.0 = (new_qty > 0.0) then
      ((abs_float old_qty *. old_avg) +. (abs_float signed *. exec_price))
      /. (abs_float old_qty +. abs_float signed)
    else exec_price
  in
  st.position <- { pos_qty = new_qty; pos_avg = new_avg };
  st.realized <- st.realized +. gross_realized -. fee;
  if closing > 0.0 then
    if gross_realized < 0.0 then (
      st.consecutive_losses <- st.consecutive_losses + 1;
      st.losses <- st.losses + 1)
    else if gross_realized > 0.0 then (
      st.consecutive_losses <- 0;
      st.wins <- st.wins + 1);
  let eq = equity st in
  if eq > st.peak_equity then st.peak_equity <- eq;
  maybe_trip st;
  {
    order_id = ord_id;
    fill_side = side;
    fill_qty = qty;
    fill_price = exec_price;
    notional = qty *. exec_price;
    realized_pnl = gross_realized -. fee;
    fee;
  }

(* Pre-trade pipeline: every predicate is a hard veto, evaluated in order. *)
let process_order st ~(order_id : string) ~(side : side) ~(kind : order_kind)
    ~(qty : float) ~(limit_price : float) : decision =
  let exec_price = match kind with Market -> st.mark | Limit -> limit_price in
  st.order_ticks <-
    List.filter (fun t -> t > st.tick - st.cfg.rate_window) st.order_ticks;
  let count_in_window = List.length st.order_ticks in
  let reduces =
    ((st.position.pos_qty > 0.0 && side = Sell)
    || (st.position.pos_qty < 0.0 && side = Buy))
    && qty <= abs_float st.position.pos_qty
  in
  let reject v =
    st.blocked <- st.blocked + 1;
    Blocked v
  in
  if qty <= 0.0 then reject (InvalidOrder "qty must be > 0")
  else if exec_price <= 0.0 then reject (InvalidOrder "price must be > 0")
  else if st.mark <= 0.0 then reject (InvalidOrder "no mark price yet")
  else if st.halted <> None && not reduces then (
    st.halted_rejects <- st.halted_rejects + 1;
    st.blocked <- st.blocked + 1;
    match st.halted with Some h -> Halted h | None -> Blocked (InvalidOrder "unreachable"))
  else if (not reduces) && count_in_window >= st.cfg.rate_limit then
    (* Token bucket: a throttled attempt does not consume budget, so a retry
       does not extend its own lockout. De-risking flow is never throttled: a
       firewall that blocks exits mid-stress manufactures the exposure it is
       meant to remove. *)
    reject
      (RateLimitExceeded
         {
           count = count_in_window + 1;
           limit = st.cfg.rate_limit;
           window = st.cfg.rate_window;
         })
  else (
    (* The order is admitted to the book: it consumes rate budget from here on,
       even if a downstream risk gate rejects it (exchange-style throttle). *)
    if not reduces then st.order_ticks <- st.order_ticks @ [ st.tick ];
    let deviation_pct = abs_float (exec_price -. st.mark) /. st.mark *. 100.0 in
    let notional = qty *. exec_price in
    let eq = equity st in
    let pct_nav = if eq > 0.0 then notional /. eq *. 100.0 else 1000.0 in
    let projected_gross =
      abs_float (st.position.pos_qty +. (if side = Buy then qty else -. qty)) *. st.mark
    in
    let projected_lev = if eq > 1.0 then projected_gross /. eq else 999.0 in
    if deviation_pct > st.cfg.max_deviation_pct then
      reject
        (FatFingerDeviation
           { price = exec_price; mark = st.mark; deviation_pct; band_pct = st.cfg.max_deviation_pct })
    else if (not reduces) && pct_nav > st.cfg.max_order_pct then
      (* Sizing gates constrain NEW risk only. A firewall that refuses to let
         a book cut risk traps the very exposure it is built to remove. *)
      reject (NotionalCapExceeded { pct_nav; cap_pct = st.cfg.max_order_pct; notional })
    else if (not reduces) && projected_lev > st.cfg.max_leverage then
      reject (LeverageLimitBreached { projected = projected_lev; limit = st.cfg.max_leverage })
    else (
      st.approved <- st.approved + 1;
      Approved (apply_fill st order_id side qty exec_price)))

(* =========================================================================
   5. Serialization of engine telemetry
   ========================================================================= *)

let config_json cfg =
  JObj
    [
      ("max_order_pct", JNum cfg.max_order_pct);
      ("max_deviation_pct", JNum cfg.max_deviation_pct);
      ("max_leverage", JNum cfg.max_leverage);
      ("max_drawdown_pct", JNum cfg.max_drawdown_pct);
      ("max_consecutive_losses", JNum (float_of_int cfg.max_consecutive_losses));
      ("rate_limit", JNum (float_of_int cfg.rate_limit));
      ("rate_window", JNum (float_of_int cfg.rate_window));
      ("fee_bps", JNum cfg.fee_bps);
    ]

let telemetry st =
  [
    ("equity", JNum (equity st));
    ("nav", JNum (equity st));
    ("initial_nav", JNum st.initial_nav);
    ("peak_equity", JNum st.peak_equity);
    ("drawdown_pct", JNum (drawdown_pct st));
    ("gross_exposure", JNum (gross_exposure st));
    ("net_exposure", JNum (net_exposure st));
    ("leverage", JNum (leverage st));
    ("position_qty", JNum st.position.pos_qty);
    ("position_avg", JNum st.position.pos_avg);
    ("realized_pnl", JNum st.realized);
    ("unrealized_pnl", JNum (st.position.pos_qty *. (st.mark -. st.position.pos_avg)));
    ("consecutive_losses", JNum (float_of_int st.consecutive_losses));
    ("wins", JNum (float_of_int st.wins));
    ("losses", JNum (float_of_int st.losses));
    ("state", JStr (match st.halted with None -> "ARMED" | Some _ -> "KILL_SWITCH_TRIPPED"));
    ("halt_reason", match st.halted with None -> JNull | Some h -> JStr (show_halt h));
    ("regime", JStr (show_regime st.prev_regime));
    ("tick", JNum (float_of_int st.tick));
    ("mark", JNum st.mark);
    ("approved", JNum (float_of_int st.approved));
    ("blocked", JNum (float_of_int st.blocked));
    ("halted_rejects", JNum (float_of_int st.halted_rejects));
    ("resets", JNum (float_of_int st.resets));
    ("config", config_json st.cfg);
  ]

let decision_fields (d : decision) =
  let decided, variant, detail =
    match d with
    | Approved f -> ("APPROVED", "Fill", show_decision d)
    | Blocked v -> ("BLOCKED", violation_tag v, show_violation v)
    | Halted h -> ("HALTED", "CircuitBreakerActive", show_decision d)
  in
  let extra =
    match d with
    | Approved f ->
        [
          ("fill_price", JNum f.fill_price);
          ("fill_qty", JNum f.fill_qty);
          ("notional", JNum f.notional);
          ("order_pnl", JNum f.realized_pnl);
          ("fee", JNum f.fee);
        ]
    | _ -> []
  in
  [ ("decision", JStr decided); ("variant", JStr variant); ("detail", JStr detail) ] @ extra

let config_of_json (d : config) (j : json) : config =
  let clamp lo hi v = if v < lo then lo else if v > hi then hi else v in
  {
    max_order_pct = clamp 0.1 100.0 (num_or "max_order_pct" d.max_order_pct j);
    max_deviation_pct = clamp 0.05 50.0 (num_or "max_deviation_pct" d.max_deviation_pct j);
    max_leverage = clamp 0.1 50.0 (num_or "max_leverage" d.max_leverage j);
    max_drawdown_pct = clamp 0.05 90.0 (num_or "max_drawdown_pct" d.max_drawdown_pct j);
    max_consecutive_losses =
      max 1 (min 50 (int_or "max_consecutive_losses" d.max_consecutive_losses j));
    rate_limit = max 1 (min 200 (int_or "rate_limit" d.rate_limit j));
    rate_window = max 1 (min 500 (int_or "rate_window" d.rate_window j));
    fee_bps = max 0.0 (min 50.0 (num_or "fee_bps" d.fee_bps j));
  }

let apply_config st (j : json) =
  st.cfg <- config_of_json st.cfg j;
  maybe_trip st

(* =========================================================================
   5b. Risk-state snapshot codec (stateless/serverless evaluation)

   A snapshot is a plain JSON object carrying every mutable field of [state],
   so an evaluation can be replayed in a cold process with zero state loss.
   ========================================================================= *)

let halt_of_string = function
  | "DrawdownCircuitBreaker" -> Some DrawdownCircuitBreaker
  | "LossStreakCircuitBreaker" -> Some LossStreakCircuitBreaker
  | "OperatorKill" -> Some OperatorKill
  | _ -> None

let regime_of_string = function
  | "VOLATILE" -> Volatile
  | "FLASH_CRASH" -> FlashCrash
  | "RECOVERY" -> Recovery
  | _ -> Calm

let state_to_json (st : state) : json =
  JObj
    [
      ("v", JNum 1.0);
      ("nav", JNum st.initial_nav);
      ("realized", JNum st.realized);
      ("qty", JNum st.position.pos_qty);
      ("avg", JNum st.position.pos_avg);
      ("peak_equity", JNum st.peak_equity);
      ("mark", JNum st.mark);
      ("tick", JNum (float_of_int st.tick));
      ("consecutive_losses", JNum (float_of_int st.consecutive_losses));
      ("wins", JNum (float_of_int st.wins));
      ("losses", JNum (float_of_int st.losses));
      ("order_ticks", JList (List.map (fun t -> JNum (float_of_int t)) st.order_ticks));
      ("halted", match st.halted with None -> JNull | Some h -> JStr (show_halt h));
      ("approved", JNum (float_of_int st.approved));
      ("blocked", JNum (float_of_int st.blocked));
      ("halted_rejects", JNum (float_of_int st.halted_rejects));
      ("resets", JNum (float_of_int st.resets));
      ("prices", JList (List.map (fun p -> JNum p) st.prices));
      ("regime", JStr (show_regime st.prev_regime));
      ("config", config_json st.cfg);
    ]

let numbers_of_json (j : json) : float list =
  match j with
  | JList xs -> List.filter_map (function JNum f -> Some f | _ -> None) xs
  | _ -> []

let state_of_json (fallback : state) (j : json) : state =
  let cfg =
    match key_opt "config" j with Some c -> config_of_json fallback.cfg c | None -> fallback.cfg
  in
  let nav =
    match num_opt "nav" j with Some n when n > 0.0 -> n | _ -> fallback.initial_nav
  in
  let peak =
    match num_opt "peak_equity" j with Some p when p > 0.0 -> p | _ -> nav
  in
  {
    cfg;
    tick = max 0 (int_or "tick" 0 j);
    mark = num_or "mark" 0.0 j;
    position = { pos_qty = num_or "qty" 0.0 j; pos_avg = num_or "avg" 0.0 j };
    initial_nav = nav;
    realized = num_or "realized" 0.0 j;
    peak_equity = peak;
    consecutive_losses = max 0 (int_or "consecutive_losses" 0 j);
    wins = max 0 (int_or "wins" 0 j);
    losses = max 0 (int_or "losses" 0 j);
    order_ticks =
      (match key_opt "order_ticks" j with
      | Some l -> List.map int_of_float (numbers_of_json l)
      | None -> []);
    halted = (match str_opt "halted" j with Some s -> halt_of_string s | None -> None);
    approved = max 0 (int_or "approved" 0 j);
    blocked = max 0 (int_or "blocked" 0 j);
    halted_rejects = max 0 (int_or "halted_rejects" 0 j);
    resets = max 0 (int_or "resets" 0 j);
    prices =
      (match key_opt "prices" j with Some l -> numbers_of_json l | None -> [])
      |> List.filteri (fun i _ -> i < 32);
    prev_regime = (match str_opt "regime" j with Some r -> regime_of_string r | None -> Calm);
  }

(* =========================================================================
   6. Command dispatch + NDJSON session loop
   ========================================================================= *)

let side_of_json (j : json) =
  match String.uppercase_ascii (str_or "side" "BUY" j) with
  | "SELL" | "S" | "SHORT" -> Sell
  | _ -> Buy

let kind_of_json (j : json) =
  match String.uppercase_ascii (str_or "type" "MARKET" j) with
  | "LIMIT" -> Limit
  | _ -> Market

let reset_book st nav cfg_json =
  st.initial_nav <- nav;
  st.realized <- 0.0;
  st.position <- { pos_qty = 0.0; pos_avg = 0.0 };
  st.peak_equity <- nav;
  st.prices <- [];
  st.tick <- 0;
  st.halted <- None;
  st.consecutive_losses <- 0;
  st.order_ticks <- [];
  st.approved <- 0;
  st.blocked <- 0;
  st.halted_rejects <- 0;
  (match cfg_json with Some c -> apply_config st c | None -> ())

(* One command = one state-machine transition. Used by stateless `eval`. *)
let run_command st (cmd : json) : decision option =
  match String.lowercase_ascii (str_or "kind" "" cmd) with
  | "order" ->
      let order_id = str_or "order_id" ("ORD-" ^ string_of_int st.tick) cmd in
      let limit_price = num_or "price" st.mark cmd in
      (* A snapshot taken before any tick carries no reference price. Adopt the
         order's own price as the first mark rather than rejecting a legitimate
         order on a cold start. *)
      if st.mark <= 0.0 && limit_price > 0.0 then st.mark <- limit_price;
      Some
        (process_order st ~order_id ~side:(side_of_json cmd) ~kind:(kind_of_json cmd)
           ~qty:(num_or "qty" 0.0 cmd) ~limit_price)
  | "tick" ->
      let price = num_or "price" st.mark cmd in
      if price > 0.0 then on_tick st price;
      None
  | "config" ->
      (match key_opt "config" cmd with
      | Some c -> apply_config st c
      | None -> apply_config st cmd);
      None
  | "reset" ->
      reset_kill_switch st;
      None
  | "noop" -> None
  | "init" ->
      let nav =
        match num_opt "nav" cmd with Some n when n > 0.0 -> n | _ -> st.initial_nav
      in
      reset_book st nav (key_opt "config" cmd);
      None
  | _ -> None

let decision_to_json (d : decision) =
  let verdict, variant, detail =
    match d with
    | Approved _ -> ("APPROVED", "Fill", show_decision d)
    | Blocked v -> ("BLOCKED", violation_tag v, show_violation v)
    | Halted _ -> ("HALTED", "CircuitBreakerActive", show_decision d)
  in
  let fill =
    match d with
    | Approved f ->
        JObj
          [
            ("order_id", JStr f.order_id);
            ("side", JStr (show_side f.fill_side));
            ("qty", JNum f.fill_qty);
            ("price", JNum f.fill_price);
            ("notional", JNum f.notional);
            ("realized_pnl", JNum f.realized_pnl);
            ("fee", JNum f.fee);
          ]
    | _ -> JNull
  in
  JObj
    [
      ("verdict", JStr verdict);
      ("variant", JStr variant);
      ("detail", JStr detail);
      ("fill", fill);
    ]

let envelope msg_id extra st =
  JObj
    (("ok", JBool true)
    :: (("msg_id", JNum (float_of_int msg_id)) :: (extra @ telemetry st)))

let handle st (req : json) : json * state =
  let msg_id = int_or "msg_id" 0 req in
  let op = str_or "op" "" req in
  let base extra = envelope msg_id extra st in
  match op with
  | "init" ->
      let nav = match num_opt "nav" req with Some n when n > 0.0 -> n | _ -> st.initial_nav in
      reset_book st nav (key_opt "config" req);
      (base [ ("op", JStr "init") ], st)
  | "tick" ->
      let price = num_or "price" st.mark req in
      if price > 0.0 then on_tick st price;
      (base [ ("op", JStr "tick") ], st)
  | "order" ->
      let order_id = str_or "order_id" ("ORD-" ^ string_of_int st.tick) req in
      let d =
        process_order st ~order_id ~side:(side_of_json req) ~kind:(kind_of_json req)
          ~qty:(num_or "qty" 0.0 req)
          ~limit_price:(num_or "price" st.mark req)
      in
      (base (("op", JStr "order") :: (("order_id", JStr order_id) :: decision_fields d)), st)
  | "config" ->
      (match key_opt "config" req with Some c -> apply_config st c | None -> ());
      (base [ ("op", JStr "config") ], st)
  | "reset" ->
      reset_kill_switch st;
      (base [ ("op", JStr "reset"); ("detail", JStr "operator reset acknowledged") ], st)
  | "state" | "snapshot" ->
      (base [ ("op", JStr "snapshot"); ("state", state_to_json st) ], st)
  | "status" -> (base [ ("op", JStr "status") ], st)
  | "ping" -> (base [ ("op", JStr "ping") ], st)
  | "eval" ->
      (* Stateless evaluation: caller supplies the risk snapshot with the
         command, so a fresh/cold process reproduces the exact next state. *)
      let st' =
        match key_opt "state" req with Some (JObj _ as s) -> state_of_json st s | _ -> st
      in
      let cmd = match key_opt "command" req with Some c -> c | None -> JObj [] in
      let t0 = Unix.gettimeofday () in
      let decision = run_command st' cmd in
      let elapsed_us = (Unix.gettimeofday () -. t0) *. 1_000_000.0 in
      let decision_json = match decision with None -> JNull | Some d -> decision_to_json d in
      ( JObj
          (("ok", JBool true)
          :: (("msg_id", JNum (float_of_int msg_id))
             :: [
                  ("op", JStr "eval");
                  ("latency_us", JNum elapsed_us);
                  ("new_state", state_to_json st');
                  ("decision", decision_json);
                  ("telemetry", JObj (telemetry st'));
                ])),
        st' )
  | "shutdown" -> (base [ ("op", JStr "shutdown") ], st)
  | other ->
      ( JObj
          [
            ("ok", JBool false);
            ("msg_id", JNum (float_of_int msg_id));
            ("error", JStr (Printf.sprintf "unknown op '%s'" other));
          ],
        st )

let emit j =
  print_string (to_string j);
  print_newline ();
  flush stdout

let () =
  set_binary_mode_in stdin true;
  set_binary_mode_out stdout true;
  let state = ref (make_state ~nav:1_000_000.0 ()) in
  let running = ref true in
  while !running do
    match (try Some (input_line stdin) with End_of_file -> None) with
    | None -> running := false
    | Some line ->
        let line = String.trim line in
        if line = "" then ()
        else
          let response =
            try
              let req = json_of_string line in
              let r, next = handle !state req in
              state := next;
              (match str_or "op" "" req with "shutdown" -> running := false | _ -> ());
              r
            with
            | Parse_error msg ->
                JObj
                  [
                    ("ok", JBool false);
                    ("error", JStr ("parse_error: " ^ msg));
                    ("echo", JStr (if String.length line > 160 then String.sub line 0 160 else line));
                  ]
            | e ->
                JObj
                  [ ("ok", JBool false); ("error", JStr ("engine_error: " ^ Printexc.to_string e)) ]
          in
          emit response
  done
