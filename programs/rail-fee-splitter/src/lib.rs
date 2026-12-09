//! Perps Rail fee splitter.
//!
//! Jupiter Perps has no integrator/builder fee on opens, so the Rail collects the builder and protocol fee for the
//! Jupiter leg in the same transaction as the trade: the trader's token account pays
//!   builder_fee  = notional * builder_bps  / 10_000   -> the builder's token account (the wallet/app/agent)
//!   protocol_fee = notional * protocol_bps / 10_000   -> the Rail treasury token account (fixed in Config)
//! and the program logs a `rail-fee` line with the route id so off-chain accounting can join it to the fill.
//!
//! Instructions (first byte = tag, little-endian fields):
//!   0 Init      { protocol_bps: u16, max_builder_bps: u16 }
//!       accounts: [admin (signer, writable, payer), config PDA ["config", mint] (writable), mint, treasury token
//!                  account (mint == mint), system program]
//!   1 PayFees   { notional_atoms: u64, builder_bps: u16, route_id: [u8; 16] }
//!       accounts: [trader (signer), trader token account (writable), builder token account (writable),
//!                  treasury token account (writable), config PDA, token program]
//!   2 SetParams { protocol_bps: u16, max_builder_bps: u16 }   admin only
//!       accounts: [admin (signer), config PDA (writable)]
//!
//! The program never holds funds: both transfers go straight from the trader to the recipients via the SPL Token
//! program, signed by the trader. It cannot move anyone's tokens on its own.

#![allow(deprecated)]

use solana_program::{
    account_info::{next_account_info, AccountInfo},
    entrypoint::ProgramResult,
    instruction::{AccountMeta, Instruction},
    msg,
    program::{invoke, invoke_signed},
    program_error::ProgramError,
    pubkey::Pubkey,
    rent::Rent,
    system_instruction, system_program,
    sysvar::Sysvar,
};

#[cfg(not(feature = "no-entrypoint"))]
solana_program::entrypoint!(process_instruction);

/// SPL Token program (classic). Token-2022 is deliberately not accepted: USDC on Solana is classic SPL.
pub const TOKEN_PROGRAM_ID: Pubkey = solana_program::pubkey!("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA");

pub const CONFIG_SEED: &[u8] = b"config";
pub const CONFIG_LEN: usize = 1 + 32 + 32 + 32 + 2 + 2 + 1; // version, admin, mint, treasury, bps, bps, bump
pub const CONFIG_VERSION: u8 = 1;
/// Hard ceilings baked into the program, whatever the admin sets.
pub const PROTOCOL_BPS_CEILING: u16 = 10;
pub const BUILDER_BPS_CEILING: u16 = 10;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u32)]
pub enum RailError {
    BadInstruction = 6000,
    BpsAboveCeiling = 6001,
    BuilderBpsAboveMax = 6002,
    WrongConfig = 6003,
    WrongTreasury = 6004,
    WrongMint = 6005,
    WrongTokenProgram = 6006,
    NotAdmin = 6007,
    ZeroNotional = 6008,
    Overflow = 6009,
    SameRecipient = 6010,
}

impl From<RailError> for ProgramError {
    fn from(e: RailError) -> Self {
        ProgramError::Custom(e as u32)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Config {
    pub admin: Pubkey,
    pub mint: Pubkey,
    pub treasury: Pubkey,
    pub protocol_bps: u16,
    pub max_builder_bps: u16,
    pub bump: u8,
}

impl Config {
    pub fn pack(&self, out: &mut [u8]) {
        out[0] = CONFIG_VERSION;
        out[1..33].copy_from_slice(self.admin.as_ref());
        out[33..65].copy_from_slice(self.mint.as_ref());
        out[65..97].copy_from_slice(self.treasury.as_ref());
        out[97..99].copy_from_slice(&self.protocol_bps.to_le_bytes());
        out[99..101].copy_from_slice(&self.max_builder_bps.to_le_bytes());
        out[101] = self.bump;
    }

    pub fn unpack(d: &[u8]) -> Result<Self, ProgramError> {
        if d.len() < CONFIG_LEN || d[0] != CONFIG_VERSION {
            return Err(RailError::WrongConfig.into());
        }
        let pk = |a: usize| Pubkey::new_from_array(d[a..a + 32].try_into().unwrap());
        Ok(Config {
            admin: pk(1),
            mint: pk(33),
            treasury: pk(65),
            protocol_bps: u16::from_le_bytes([d[97], d[98]]),
            max_builder_bps: u16::from_le_bytes([d[99], d[100]]),
            bump: d[101],
        })
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RailIx {
    Init { protocol_bps: u16, max_builder_bps: u16 },
    PayFees { notional_atoms: u64, builder_bps: u16, route_id: [u8; 16] },
    SetParams { protocol_bps: u16, max_builder_bps: u16 },
}

impl RailIx {
    pub fn unpack(d: &[u8]) -> Result<Self, ProgramError> {
        let (&tag, rest) = d.split_first().ok_or(RailError::BadInstruction)?;
        let u16_at = |a: usize| -> Result<u16, ProgramError> {
            rest.get(a..a + 2).map(|b| u16::from_le_bytes([b[0], b[1]])).ok_or(RailError::BadInstruction.into())
        };
        match tag {
            0 | 2 if rest.len() == 4 => {
                let (p, m) = (u16_at(0)?, u16_at(2)?);
                Ok(if tag == 0 {
                    RailIx::Init { protocol_bps: p, max_builder_bps: m }
                } else {
                    RailIx::SetParams { protocol_bps: p, max_builder_bps: m }
                })
            }
            1 if rest.len() == 8 + 2 + 16 => Ok(RailIx::PayFees {
                notional_atoms: u64::from_le_bytes(rest[0..8].try_into().unwrap()),
                builder_bps: u16_at(8)?,
                route_id: rest[10..26].try_into().unwrap(),
            }),
            _ => Err(RailError::BadInstruction.into()),
        }
    }

    pub fn pack(&self) -> Vec<u8> {
        match *self {
            RailIx::Init { protocol_bps, max_builder_bps } | RailIx::SetParams { protocol_bps, max_builder_bps } => {
                let tag = if matches!(self, RailIx::Init { .. }) { 0 } else { 2 };
                let mut v = vec![tag];
                v.extend_from_slice(&protocol_bps.to_le_bytes());
                v.extend_from_slice(&max_builder_bps.to_le_bytes());
                v
            }
            RailIx::PayFees { notional_atoms, builder_bps, route_id } => {
                let mut v = vec![1];
                v.extend_from_slice(&notional_atoms.to_le_bytes());
                v.extend_from_slice(&builder_bps.to_le_bytes());
                v.extend_from_slice(&route_id);
                v
            }
        }
    }
}

/// Fee in token atoms, rounded down (the trader never pays more than the quoted bps).
pub fn fee_atoms(notional_atoms: u64, bps: u16) -> Result<u64, ProgramError> {
    let f = (notional_atoms as u128)
        .checked_mul(bps as u128)
        .ok_or(RailError::Overflow)?
        / 10_000u128;
    u64::try_from(f).map_err(|_| RailError::Overflow.into())
}

pub fn config_address(program_id: &Pubkey, mint: &Pubkey) -> (Pubkey, u8) {
    Pubkey::find_program_address(&[CONFIG_SEED, mint.as_ref()], program_id)
}

fn check_params(protocol_bps: u16, max_builder_bps: u16) -> ProgramResult {
    if protocol_bps > PROTOCOL_BPS_CEILING || max_builder_bps > BUILDER_BPS_CEILING {
        return Err(RailError::BpsAboveCeiling.into());
    }
    Ok(())
}

/// Mint of a classic SPL token account, checking the account is owned by the token program.
fn token_mint(acc: &AccountInfo) -> Result<Pubkey, ProgramError> {
    if *acc.owner != TOKEN_PROGRAM_ID {
        return Err(RailError::WrongTokenProgram.into());
    }
    let d = acc.try_borrow_data()?;
    if d.len() != 165 {
        return Err(RailError::WrongMint.into());
    }
    Ok(Pubkey::new_from_array(d[0..32].try_into().unwrap()))
}

fn token_transfer<'a>(
    token_program: &AccountInfo<'a>,
    from: &AccountInfo<'a>,
    to: &AccountInfo<'a>,
    authority: &AccountInfo<'a>,
    amount: u64,
) -> ProgramResult {
    if amount == 0 {
        return Ok(());
    }
    let mut data = vec![3u8]; // spl_token::instruction::TokenInstruction::Transfer
    data.extend_from_slice(&amount.to_le_bytes());
    let ix = Instruction {
        program_id: TOKEN_PROGRAM_ID,
        accounts: vec![
            AccountMeta::new(*from.key, false),
            AccountMeta::new(*to.key, false),
            AccountMeta::new_readonly(*authority.key, true),
        ],
        data,
    };
    invoke(&ix, &[from.clone(), to.clone(), authority.clone(), token_program.clone()])
}

pub fn process_instruction(program_id: &Pubkey, accounts: &[AccountInfo], data: &[u8]) -> ProgramResult {
    match RailIx::unpack(data)? {
        RailIx::Init { protocol_bps, max_builder_bps } => init(program_id, accounts, protocol_bps, max_builder_bps),
        RailIx::PayFees { notional_atoms, builder_bps, route_id } => {
            pay_fees(program_id, accounts, notional_atoms, builder_bps, route_id)
        }
        RailIx::SetParams { protocol_bps, max_builder_bps } => {
            set_params(program_id, accounts, protocol_bps, max_builder_bps)
        }
    }
}

fn init(program_id: &Pubkey, accounts: &[AccountInfo], protocol_bps: u16, max_builder_bps: u16) -> ProgramResult {
    let it = &mut accounts.iter();
    let admin = next_account_info(it)?;
    let config = next_account_info(it)?;
    let mint = next_account_info(it)?;
    let treasury = next_account_info(it)?;
    let system = next_account_info(it)?;
    if !admin.is_signer {
        return Err(ProgramError::MissingRequiredSignature);
    }
    if *system.key != system_program::ID {
        return Err(ProgramError::IncorrectProgramId);
    }
    check_params(protocol_bps, max_builder_bps)?;
    if *mint.owner != TOKEN_PROGRAM_ID {
        return Err(RailError::WrongMint.into());
    }
    if token_mint(treasury)? != *mint.key {
        return Err(RailError::WrongMint.into());
    }
    let (addr, bump) = config_address(program_id, mint.key);
    if addr != *config.key {
        return Err(RailError::WrongConfig.into());
    }
    if !config.data_is_empty() {
        return Err(ProgramError::AccountAlreadyInitialized);
    }
    let lamports = Rent::get()?.minimum_balance(CONFIG_LEN);
    invoke_signed(
        &system_instruction::create_account(admin.key, config.key, lamports, CONFIG_LEN as u64, program_id),
        &[admin.clone(), config.clone(), system.clone()],
        &[&[CONFIG_SEED, mint.key.as_ref(), &[bump]]],
    )?;
    let cfg = Config {
        admin: *admin.key,
        mint: *mint.key,
        treasury: *treasury.key,
        protocol_bps,
        max_builder_bps,
        bump,
    };
    cfg.pack(&mut config.try_borrow_mut_data()?);
    msg!("rail-init protocol_bps={} max_builder_bps={}", protocol_bps, max_builder_bps);
    Ok(())
}

fn load_config(program_id: &Pubkey, config: &AccountInfo) -> Result<Config, ProgramError> {
    if config.owner != program_id {
        return Err(RailError::WrongConfig.into());
    }
    let cfg = Config::unpack(&config.try_borrow_data()?)?;
    let addr = Pubkey::create_program_address(&[CONFIG_SEED, cfg.mint.as_ref(), &[cfg.bump]], program_id)
        .map_err(|_| RailError::WrongConfig)?;
    if addr != *config.key {
        return Err(RailError::WrongConfig.into());
    }
    Ok(cfg)
}

fn pay_fees(
    program_id: &Pubkey,
    accounts: &[AccountInfo],
    notional_atoms: u64,
    builder_bps: u16,
    route_id: [u8; 16],
) -> ProgramResult {
    let it = &mut accounts.iter();
    let trader = next_account_info(it)?;
    let trader_ta = next_account_info(it)?;
    let builder_ta = next_account_info(it)?;
    let treasury = next_account_info(it)?;
    let config = next_account_info(it)?;
    let token_program = next_account_info(it)?;
    if !trader.is_signer {
        return Err(ProgramError::MissingRequiredSignature);
    }
    if *token_program.key != TOKEN_PROGRAM_ID {
        return Err(RailError::WrongTokenProgram.into());
    }
    let cfg = load_config(program_id, config)?;
    if *treasury.key != cfg.treasury {
        return Err(RailError::WrongTreasury.into());
    }
    if notional_atoms == 0 {
        return Err(RailError::ZeroNotional.into());
    }
    if builder_bps > cfg.max_builder_bps {
        return Err(RailError::BuilderBpsAboveMax.into());
    }
    for acc in [trader_ta, builder_ta, treasury] {
        if token_mint(acc)? != cfg.mint {
            return Err(RailError::WrongMint.into());
        }
    }
    if builder_ta.key == trader_ta.key {
        return Err(RailError::SameRecipient.into());
    }
    let builder_fee = fee_atoms(notional_atoms, builder_bps)?;
    let protocol_fee = fee_atoms(notional_atoms, cfg.protocol_bps)?;
    token_transfer(token_program, trader_ta, builder_ta, trader, builder_fee)?;
    token_transfer(token_program, trader_ta, treasury, trader, protocol_fee)?;
    let rid: String = route_id.iter().map(|b| format!("{:02x}", b)).collect();
    msg!(
        "rail-fee route={} notional={} builder={} builder_bps={} protocol={} protocol_bps={}",
        rid,
        notional_atoms,
        builder_fee,
        builder_bps,
        protocol_fee,
        cfg.protocol_bps
    );
    Ok(())
}

fn set_params(program_id: &Pubkey, accounts: &[AccountInfo], protocol_bps: u16, max_builder_bps: u16) -> ProgramResult {
    let it = &mut accounts.iter();
    let admin = next_account_info(it)?;
    let config = next_account_info(it)?;
    if !admin.is_signer {
        return Err(ProgramError::MissingRequiredSignature);
    }
    let mut cfg = load_config(program_id, config)?;
    if cfg.admin != *admin.key {
        return Err(RailError::NotAdmin.into());
    }
    check_params(protocol_bps, max_builder_bps)?;
    cfg.protocol_bps = protocol_bps;
    cfg.max_builder_bps = max_builder_bps;
    cfg.pack(&mut config.try_borrow_mut_data()?);
    msg!("rail-params protocol_bps={} max_builder_bps={}", protocol_bps, max_builder_bps);
    Ok(())
}

#[cfg(test)]
mod unit {
    use super::*;

    #[test]
    fn fee_math_rounds_down_and_never_overflows() {
        assert_eq!(fee_atoms(10_000_000_000, 5).unwrap(), 5_000_000); // $10k at 5 bps = $5
        assert_eq!(fee_atoms(1, 10).unwrap(), 0);
        assert_eq!(fee_atoms(u64::MAX, 10).unwrap(), u64::MAX / 1000);
    }

    #[test]
    fn ix_roundtrip() {
        for ix in [
            RailIx::Init { protocol_bps: 1, max_builder_bps: 10 },
            RailIx::SetParams { protocol_bps: 2, max_builder_bps: 7 },
            RailIx::PayFees { notional_atoms: 123, builder_bps: 5, route_id: [7; 16] },
        ] {
            assert_eq!(RailIx::unpack(&ix.pack()).unwrap(), ix);
        }
        assert!(RailIx::unpack(&[]).is_err());
        assert!(RailIx::unpack(&[1, 0, 0]).is_err());
        assert!(RailIx::unpack(&[9, 0, 0, 0, 0]).is_err());
    }
}
