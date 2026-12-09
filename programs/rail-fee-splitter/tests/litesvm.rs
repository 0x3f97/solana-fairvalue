//! Runs the compiled SBF program (target/deploy/rail_fee_splitter.so, `cargo build-sbf` first) inside LiteSVM
//! against the real SPL Token program. In-process VM: no validator, no network, no real keys or funds.
use litesvm::LiteSVM;
use rail_fee_splitter::{config_address, Config, RailIx, TOKEN_PROGRAM_ID};
use solana_sdk::{
    instruction::{AccountMeta, Instruction, InstructionError},
    program_pack::Pack,
    pubkey::Pubkey,
    signature::{Keypair, Signer},
    system_instruction, system_program,
    transaction::{Transaction, TransactionError},
};

const USDC: u64 = 1_000_000;

struct Env {
    svm: LiteSVM,
    program: Pubkey,
    admin: Keypair,
    mint: Pubkey,
    treasury: Pubkey,
    config: Pubkey,
}

fn send(svm: &mut LiteSVM, ixs: &[Instruction], payer: &Keypair, extra: &[&Keypair]) -> Result<Vec<String>, TransactionError> {
    let mut signers: Vec<&Keypair> = vec![payer];
    signers.extend_from_slice(extra);
    let tx = Transaction::new_signed_with_payer(ixs, Some(&payer.pubkey()), &signers, svm.latest_blockhash());
    let out = svm.send_transaction(tx).map(|m| m.logs).map_err(|e| e.err);
    svm.expire_blockhash(); // fresh blockhash per tx so identical retries are not deduplicated
    out
}

fn create_mint(svm: &mut LiteSVM, payer: &Keypair) -> Pubkey {
    let mint = Keypair::new();
    let rent = svm.minimum_balance_for_rent_exemption(spl_token::state::Mint::LEN);
    send(svm, &[
        system_instruction::create_account(&payer.pubkey(), &mint.pubkey(), rent, spl_token::state::Mint::LEN as u64, &TOKEN_PROGRAM_ID),
        spl_token::instruction::initialize_mint2(&TOKEN_PROGRAM_ID, &mint.pubkey(), &payer.pubkey(), None, 6).unwrap(),
    ], payer, &[&mint]).unwrap();
    mint.pubkey()
}

fn create_token_account(svm: &mut LiteSVM, payer: &Keypair, mint: &Pubkey, owner: &Pubkey) -> Pubkey {
    let acc = Keypair::new();
    let rent = svm.minimum_balance_for_rent_exemption(spl_token::state::Account::LEN);
    send(svm, &[
        system_instruction::create_account(&payer.pubkey(), &acc.pubkey(), rent, spl_token::state::Account::LEN as u64, &TOKEN_PROGRAM_ID),
        spl_token::instruction::initialize_account3(&TOKEN_PROGRAM_ID, &acc.pubkey(), mint, owner).unwrap(),
    ], payer, &[&acc]).unwrap();
    acc.pubkey()
}

fn mint_to(svm: &mut LiteSVM, payer: &Keypair, mint: &Pubkey, to: &Pubkey, amount: u64) {
    send(svm, &[spl_token::instruction::mint_to(&TOKEN_PROGRAM_ID, mint, to, &payer.pubkey(), &[], amount).unwrap()], payer, &[]).unwrap();
}

fn balance(svm: &LiteSVM, acc: &Pubkey) -> u64 {
    spl_token::state::Account::unpack(&svm.get_account(acc).unwrap().data).unwrap().amount
}

fn init_ix(env_program: &Pubkey, admin: &Pubkey, config: &Pubkey, mint: &Pubkey, treasury: &Pubkey, p: u16, m: u16) -> Instruction {
    Instruction {
        program_id: *env_program,
        accounts: vec![
            AccountMeta::new(*admin, true),
            AccountMeta::new(*config, false),
            AccountMeta::new_readonly(*mint, false),
            AccountMeta::new_readonly(*treasury, false),
            AccountMeta::new_readonly(system_program::ID, false),
        ],
        data: RailIx::Init { protocol_bps: p, max_builder_bps: m }.pack(),
    }
}

fn pay_ix(env: &Env, trader: &Pubkey, trader_ta: &Pubkey, builder_ta: &Pubkey, treasury: &Pubkey, notional: u64, bps: u16) -> Instruction {
    Instruction {
        program_id: env.program,
        accounts: vec![
            AccountMeta::new_readonly(*trader, true),
            AccountMeta::new(*trader_ta, false),
            AccountMeta::new(*builder_ta, false),
            AccountMeta::new(*treasury, false),
            AccountMeta::new_readonly(env.config, false),
            AccountMeta::new_readonly(TOKEN_PROGRAM_ID, false),
        ],
        data: RailIx::PayFees { notional_atoms: notional, builder_bps: bps, route_id: *b"rail-route-00001" }.pack(),
    }
}

fn setup() -> Env {
    let mut svm = LiteSVM::new();
    let program = Pubkey::new_unique();
    let so = concat!(env!("CARGO_MANIFEST_DIR"), "/target/deploy/rail_fee_splitter.so");
    svm.add_program_from_file(program, so).expect("run `cargo build-sbf` first");
    let admin = Keypair::new();
    svm.airdrop(&admin.pubkey(), 10_000_000_000).unwrap();
    let mint = create_mint(&mut svm, &admin);
    let treasury_owner = Pubkey::new_unique();
    let treasury = create_token_account(&mut svm, &admin, &mint, &treasury_owner);
    let (config, _) = config_address(&program, &mint);
    send(&mut svm, &[init_ix(&program, &admin.pubkey(), &config, &mint, &treasury, 1, 10)], &admin, &[]).unwrap();
    Env { svm, program, admin, mint, treasury, config }
}

fn trader(env: &mut Env, usdc: u64) -> (Keypair, Pubkey) {
    let t = Keypair::new();
    env.svm.airdrop(&t.pubkey(), 1_000_000_000).unwrap();
    let ta = create_token_account(&mut env.svm, &env.admin, &env.mint, &t.pubkey());
    mint_to(&mut env.svm, &env.admin, &env.mint, &ta, usdc * USDC);
    (t, ta)
}

fn custom(e: TransactionError) -> u32 {
    match e {
        TransactionError::InstructionError(_, InstructionError::Custom(c)) => c,
        other => panic!("unexpected error {other:?}"),
    }
}

#[test]
fn init_writes_config() {
    let env = setup();
    let acc = env.svm.get_account(&env.config).unwrap();
    assert_eq!(acc.owner, env.program);
    let cfg = Config::unpack(&acc.data).unwrap();
    assert_eq!((cfg.admin, cfg.mint, cfg.treasury), (env.admin.pubkey(), env.mint, env.treasury));
    assert_eq!((cfg.protocol_bps, cfg.max_builder_bps), (1, 10));
}

#[test]
fn pays_builder_and_protocol_in_one_tx() {
    let mut env = setup();
    let (t, t_ta) = trader(&mut env, 50_000);
    let builder_ta = create_token_account(&mut env.svm, &env.admin, &env.mint, &Pubkey::new_unique());
    // $25,000 Jupiter leg at 5 bps builder + 1 bp protocol = $12.50 + $2.50
    let ix = pay_ix(&env, &t.pubkey(), &t_ta, &builder_ta, &env.treasury, 25_000 * USDC, 5);
    let logs = send(&mut env.svm, &[ix], &t, &[]).unwrap();
    assert_eq!(balance(&env.svm, &builder_ta), 12_500_000);
    assert_eq!(balance(&env.svm, &env.treasury), 2_500_000);
    assert_eq!(balance(&env.svm, &t_ta), 50_000 * USDC - 15_000_000);
    let line = logs.iter().find(|l| l.contains("rail-fee")).expect("rail-fee log");
    assert!(line.contains("route=7261696c2d726f7574652d3030303031"), "{line}");
    assert!(line.contains("builder=12500000") && line.contains("protocol=2500000"), "{line}");
}

#[test]
fn zero_builder_bps_still_pays_protocol() {
    let mut env = setup();
    let (t, t_ta) = trader(&mut env, 1_000);
    let builder_ta = create_token_account(&mut env.svm, &env.admin, &env.mint, &Pubkey::new_unique());
    let ix = pay_ix(&env, &t.pubkey(), &t_ta, &builder_ta, &env.treasury, 1_000 * USDC, 0);
    send(&mut env.svm, &[ix], &t, &[]).unwrap();
    assert_eq!(balance(&env.svm, &builder_ta), 0);
    assert_eq!(balance(&env.svm, &env.treasury), 100_000);
}

#[test]
fn rejects_builder_bps_above_max() {
    let mut env = setup();
    let (t, t_ta) = trader(&mut env, 1_000);
    let builder_ta = create_token_account(&mut env.svm, &env.admin, &env.mint, &Pubkey::new_unique());
    let ix = pay_ix(&env, &t.pubkey(), &t_ta, &builder_ta, &env.treasury, 1_000 * USDC, 11);
    let err = send(&mut env.svm, &[ix], &t, &[]).unwrap_err();
    assert_eq!(custom(err), 6002);
    assert_eq!(balance(&env.svm, &t_ta), 1_000 * USDC);
}

#[test]
fn rejects_spoofed_treasury() {
    let mut env = setup();
    let (t, t_ta) = trader(&mut env, 1_000);
    let builder_ta = create_token_account(&mut env.svm, &env.admin, &env.mint, &Pubkey::new_unique());
    let fake = create_token_account(&mut env.svm, &env.admin, &env.mint, &Pubkey::new_unique());
    let ix = pay_ix(&env, &t.pubkey(), &t_ta, &builder_ta, &fake, 1_000 * USDC, 5);
    let err = send(&mut env.svm, &[ix], &t, &[]).unwrap_err();
    assert_eq!(custom(err), 6004);
}

#[test]
fn rejects_wrong_mint_builder_account() {
    let mut env = setup();
    let (t, t_ta) = trader(&mut env, 1_000);
    let admin = env.admin.insecure_clone();
    let other_mint = create_mint(&mut env.svm, &admin);
    let builder_ta = create_token_account(&mut env.svm, &admin, &other_mint, &Pubkey::new_unique());
    let ix = pay_ix(&env, &t.pubkey(), &t_ta, &builder_ta, &env.treasury, 1_000 * USDC, 5);
    let err = send(&mut env.svm, &[ix], &t, &[]).unwrap_err();
    assert_eq!(custom(err), 6005);
}

#[test]
fn rejects_unsigned_trader_and_foreign_token_account() {
    let mut env = setup();
    let (t, t_ta) = trader(&mut env, 1_000);
    let builder_ta = create_token_account(&mut env.svm, &env.admin, &env.mint, &Pubkey::new_unique());
    // Attacker signs as "trader" but points at the victim's token account: the token program refuses (owner mismatch).
    let attacker = Keypair::new();
    env.svm.airdrop(&attacker.pubkey(), 1_000_000_000).unwrap();
    let ix = pay_ix(&env, &attacker.pubkey(), &t_ta, &builder_ta, &env.treasury, 1_000 * USDC, 5);
    assert!(send(&mut env.svm, &[ix], &attacker, &[]).is_err());
    assert_eq!(balance(&env.svm, &t_ta), 1_000 * USDC);
    // Trader not marked signer: program refuses before any transfer.
    let mut ix = pay_ix(&env, &t.pubkey(), &t_ta, &builder_ta, &env.treasury, 1_000 * USDC, 5);
    ix.accounts[0].is_signer = false;
    let payer = env.admin.insecure_clone();
    let err = send(&mut env.svm, &[ix], &payer, &[]).unwrap_err();
    assert_eq!(err, TransactionError::InstructionError(0, InstructionError::MissingRequiredSignature));
}

#[test]
fn rejects_config_from_another_program_owner() {
    let mut env = setup();
    let (t, t_ta) = trader(&mut env, 1_000);
    let builder_ta = create_token_account(&mut env.svm, &env.admin, &env.mint, &Pubkey::new_unique());
    let mut ix = pay_ix(&env, &t.pubkey(), &t_ta, &builder_ta, &env.treasury, 1_000 * USDC, 5);
    ix.accounts[4].pubkey = env.treasury; // not our config
    let err = send(&mut env.svm, &[ix], &t, &[]).unwrap_err();
    assert_eq!(custom(err), 6003);
}

#[test]
fn set_params_admin_only_and_capped() {
    let mut env = setup();
    let set = |admin: &Pubkey, p: u16, m: u16, program: Pubkey, config: Pubkey| Instruction {
        program_id: program,
        accounts: vec![AccountMeta::new_readonly(*admin, true), AccountMeta::new(config, false)],
        data: RailIx::SetParams { protocol_bps: p, max_builder_bps: m }.pack(),
    };
    let mallory = Keypair::new();
    env.svm.airdrop(&mallory.pubkey(), 1_000_000_000).unwrap();
    let err = send(&mut env.svm, &[set(&mallory.pubkey(), 0, 10, env.program, env.config)], &mallory, &[]).unwrap_err();
    assert_eq!(custom(err), 6007);
    let admin = env.admin.insecure_clone();
    let err = send(&mut env.svm, &[set(&admin.pubkey(), 11, 10, env.program, env.config)], &admin, &[]).unwrap_err();
    assert_eq!(custom(err), 6001);
    send(&mut env.svm, &[set(&admin.pubkey(), 2, 8, env.program, env.config)], &admin, &[]).unwrap();
    let cfg = Config::unpack(&env.svm.get_account(&env.config).unwrap().data).unwrap();
    assert_eq!((cfg.protocol_bps, cfg.max_builder_bps), (2, 8));
}

#[test]
fn init_twice_fails() {
    let mut env = setup();
    let admin = env.admin.insecure_clone();
    let ix = init_ix(&env.program, &admin.pubkey(), &env.config, &env.mint, &env.treasury, 1, 10);
    assert!(send(&mut env.svm, &[ix], &admin, &[]).is_err());
}
