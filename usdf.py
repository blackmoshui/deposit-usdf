from web3 import Web3
from eth_account import Account
from eth_account.messages import encode_defunct
import json
import os
from pathlib import Path
from eth_account import Account
import bip44.utils
from mnemonic import Mnemonic
import time
from datetime import datetime
import requests
import loguru
from loguru import logger
import random
from collections import defaultdict
import hashlib
import uuid

# Configure logger
logger.add("deposit_usdf.log", rotation="10 MB", level="INFO")

class WalletManager:
    def __init__(self, wallets_dir):
        """
        初始化钱包管理器
        :param wallets_dir: 包含钱包JSON文件的目录路径
        """
        self.wallets_dir = Path(wallets_dir)
        self.wallets = []
        self.load_wallets()
    
    def load_wallets(self):
        """加载目录中的所有钱包文件"""
        for file_path in self.wallets_dir.glob('*.json'):
            try:
                with open(file_path, 'r') as f:
                    wallet_data = json.load(f)
                    self.wallets.append(wallet_data)
            except Exception as e:
                logger.error(f"加载钱包文件 {file_path} 失败: {str(e)}")

class BscTransaction:
    def __init__(self, proxy_pool=None):
        self.proxy_pool = proxy_pool
        self.max_retries = 3
        self.retry_delay = 2
        self.BSC_RPC_URLS = [
            "https://bsc-dataseed1.binance.org/",
            "https://bsc-dataseed2.binance.org/",
            "https://bsc-dataseed3.binance.org/",
            "https://bsc-dataseed4.binance.org/",
            "https://bsc.nodereal.io",
            # "https://rpc.ankr.com/bsc",
            "https://bsc.publicnode.com",
            "https://1rpc.io/bnb"
        ]

        self.reconnect()

    def reconnect(self):
        """重新连接到随机节点"""
        BSC_RPC_URL = random.choice(self.BSC_RPC_URLS)
        if self.proxy_pool:
            proxy = self.proxy_pool.get_random_proxy()
            provider = Web3.HTTPProvider(
                BSC_RPC_URL,
                request_kwargs={
                    "proxies": {"http": proxy, "https": proxy}
                }
            )
        else:
            provider = Web3.HTTPProvider(BSC_RPC_URL)
        self.web3 = Web3(provider)

    def with_retry(self, func, *args, **kwargs):
        """带重试机制的函数执行器"""
        for attempt in range(self.max_retries):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                if attempt == self.max_retries - 1:
                    raise e
                logger.warning(f"操作失败，尝试重新连接并重试 ({attempt + 1}/{self.max_retries})")
                self.reconnect()
                time.sleep(self.retry_delay)

    def get_token_balance(self, token_address, wallet_address):
        """查询代币余额"""
        try:
            # ERC20 ABI
            abi = [{"constant":True,"inputs":[{"name":"_owner","type":"address"}],"name":"balanceOf","outputs":[{"name":"balance","type":"uint256"}],"type":"function"}]
            contract = self.web3.eth.contract(address=token_address, abi=abi)
            balance = self.with_retry(
                contract.functions.balanceOf(wallet_address).call
            )
            return balance
        except Exception as e:
            logger.error(f"查询代币余额失败: {str(e)}")
            return None

    def approve_token(self, token_address, spender_address, amount, private_key):
        """授权代币"""
        try:
            # ERC20 approve ABI
            abi = [
                {"constant":True,"inputs":[{"name":"_owner","type":"address"},{"name":"_spender","type":"address"}],"name":"allowance","outputs":[{"name":"","type":"uint256"}],"type":"function"},
                {"constant":False,"inputs":[{"name":"_spender","type":"address"},{"name":"_value","type":"uint256"}],"name":"approve","outputs":[{"name":"","type":"bool"}],"type":"function"}
            ]
            contract = self.web3.eth.contract(address=token_address, abi=abi)
            
            account = Account.from_key(private_key)
            
            # 检查已有授权额度
            current_allowance = self.with_retry(
                contract.functions.allowance(account.address, spender_address).call
            )
            
            if current_allowance >= amount:
                logger.info("已有足够授权额度，无需再次授权")
                return True
                
            # 构建交易
            tx = contract.functions.approve(
                spender_address,
                amount
            ).build_transaction({
                'from': account.address,
                'nonce': self.web3.eth.get_transaction_count(account.address),
                'gas': 69771,  # 可以根据需要调整
                'gasPrice': self.web3.eth.gas_price,
                'chainId': 56
            })
            
            # 签名并发送交易
            signed_tx = self.web3.eth.account.sign_transaction(tx, private_key)
            tx_hash = self.with_retry(
                self.web3.eth.send_raw_transaction,
                signed_tx.rawTransaction
            )
            return self.web3.to_hex(tx_hash)
            
        except Exception as e:
            logger.error(f"授权代币失败: {str(e)}")
            return None

    def deposit_token(self, contract_address, amount, private_key):
        """调用deposit函数"""
        try:
            # deposit函数的ABI
            abi = [{"inputs":[{"internalType":"uint256","name":"amountIn","type":"uint256"}],"name":"deposit","outputs":[],"stateMutability":"nonpayable","type":"function"}]
            contract = self.web3.eth.contract(address=contract_address, abi=abi)
            
            account = Account.from_key(private_key)
            
            # 构建交易
            tx = contract.functions.deposit(amount).build_transaction({
                'from': account.address,
                'nonce': self.web3.eth.get_transaction_count(account.address),
                'gas': 171045,  # deposit可能需要更多gas
                'gasPrice': self.web3.eth.gas_price,
                'chainId': 56
            })
            
            # 签名并发送交易
            signed_tx = self.web3.eth.account.sign_transaction(tx, private_key)
            tx_hash = self.with_retry(
                self.web3.eth.send_raw_transaction,
                signed_tx.rawTransaction
            )
            return self.web3.to_hex(tx_hash)
            
        except Exception as e:
            logger.error(f"Deposit失败: {str(e)}")
            return None

    def wait_for_transaction(self, tx_hash, timeout=180):
        """等待交易确认"""
        start_time = time.time()
        check_count = 0
        max_not_found_retries = 10  # 最多尝试30次找不到交易就认为交易失败
        not_found_count = 0
        
        while time.time() - start_time < timeout:
            try:
                check_count += 1
                # 每5次检查就重新连接一次，避免节点响应问题
                if check_count % 5 == 0:
                    logger.info("重新连接节点...")
                    self.reconnect()
                
                receipt = self.web3.eth.get_transaction_receipt(tx_hash)
                if receipt:
                    logger.info(f"交易状态: {receipt['status']}")
                    logger.info(f"确认区块: {receipt['blockNumber']}")
                    if receipt['status'] == 1:
                        logger.success(f"交易成功确认: https://bscscan.com/tx/{tx_hash}")
                        return True
                    elif receipt['status'] == 0:
                        logger.error(f"交易失败: https://bscscan.com/tx/{tx_hash}")
                        return False
                else:
                    not_found_count += 1
                    if not_found_count >= max_not_found_retries:
                        logger.error(f"交易 {tx_hash} 在链上找不到，可能已经丢失")
                        return False
                    logger.info(f"等待交易确认中... ({int(time.time() - start_time)}s)")
            except Exception as e:
                if "not found" in str(e).lower():
                    not_found_count += 1
                    if not_found_count >= max_not_found_retries:
                        logger.error(f"交易 {tx_hash} 在链上找不到，可能已经丢失")
                        return False
                logger.warning(f"获取交易状态时出错: {str(e)}")
                # 如果出错，立即重新连接节点
                self.reconnect()
            
            time.sleep(2)
        
        # 超时前最后检查一次链上状态
        try:
            receipt = self.web3.eth.get_transaction_receipt(tx_hash)
            if receipt and receipt['status'] == 1:
                logger.success(f"最终确认交易成功: https://bscscan.com/tx/{tx_hash}")
                return True
        except Exception:
            pass
            
        logger.error(f"交易确认超时: https://bscscan.com/tx/{tx_hash}")
        raise TimeoutError(f"交易 {tx_hash} 确认超时")

    def check_transaction_on_chain(self, tx_hash):
        """直接查询链上交易状态"""
        try:
            receipt = self.web3.eth.get_transaction_receipt(tx_hash)
            if receipt:
                return receipt['status'] == 1
        except Exception as e:
            logger.error(f"查询链上状态失败: {str(e)}")
        return False

class TransactionStatus:
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"

class WalletTask:
    def __init__(self, wallet_address):
        self.wallet_address = wallet_address
        self.status = {
            'bnb_check': TransactionStatus.PENDING,
            'token1_balance': TransactionStatus.PENDING,
            'token1_approve': TransactionStatus.PENDING,
            'token1_deposit': TransactionStatus.PENDING,
            'token2_balance': TransactionStatus.PENDING,
            'token2_approve': TransactionStatus.PENDING,
            'token2_deposit': TransactionStatus.PENDING
        }
        self.last_error = None
        self.skip_token2 = None  # 记录是否跳过token2的决策
        self.token_balance = None  # 添加token_balance属性

class TransactionManager:
    def __init__(self, proxy_pool=None):
        self.bsc = BscTransaction(proxy_pool)
        self.tasks = {}
        self.progress_file = "transaction_progress.json"
        self.load_progress()
        
    def load_progress(self):
        """从文件加载进度"""
        try:
            if os.path.exists(self.progress_file):
                with open(self.progress_file, 'r') as f:
                    saved_tasks = json.load(f)
                    for addr, data in saved_tasks.items():
                        task = WalletTask(addr)
                        # 兼容旧格式：如果data直接就是status字典
                        if isinstance(data, dict) and all(key in data for key in ['status', 'skip_token2', 'last_error']):
                            task.status = data['status']
                            task.skip_token2 = data.get('skip_token2')
                            task.last_error = data.get('last_error')
                        else:
                            # 旧格式：data直接就是status字典
                            task.status = data
                            task.skip_token2 = None
                            task.last_error = None
                        self.tasks[addr] = task
        except Exception as e:
            logger.error(f"加载进度文件失败: {str(e)}")

    def save_progress(self):
        """保存进度到文件"""
        try:
            progress = {
                addr: {
                    'status': task.status,
                    'skip_token2': task.skip_token2,
                    'last_error': task.last_error
                }
                for addr, task in self.tasks.items()
            }
            with open(self.progress_file, 'w') as f:
                json.dump(progress, f, indent=2)
        except Exception as e:
            logger.error(f"保存进度文件失败: {str(e)}")

    def check_final_token(self, wallet_address):
        """检查是否已经有最终的token"""
        try:
            final_token_addr = "0x917AF46B3C3c6e1Bb7286B9F59637Fb7C65851Fb"
            balance = self.bsc.get_token_balance(final_token_addr, wallet_address)
            if balance and balance > 0:
                logger.info(f"钱包 {wallet_address} 已经有最终token，余额: {balance}")
                return True
            return False
        except Exception as e:
            logger.error(f"检查最终token失败: {str(e)}")
            return False

    def check_bnb_balance(self, wallet_address):
        """检查BNB余额是否足够支付gas"""
        try:
            balance = self.bsc.web3.eth.get_balance(wallet_address)
            balance_in_bnb = self.bsc.web3.from_wei(balance, 'ether')
            
            # 设置最小所需BNB余额（比如0.005 BNB）
            MIN_BNB = 0.0005
            
            if balance_in_bnb < MIN_BNB:
                logger.warning(f"钱包 {wallet_address} BNB余额不足: {balance_in_bnb} BNB")
                return False
            return True
        except Exception as e:
            logger.error(f"检查BNB余额失败: {str(e)}")
            return False

    def check_token2_balance(self, wallet_address):
        """检查是否已经有token2"""
        try:
            token2_addr = "0x5A110fC00474038f6c02E89C707D638602EA44B5"  # token2地址
            balance = self.bsc.get_token_balance(token2_addr, wallet_address)
            if balance and balance > 0:
                logger.info(f"钱包 {wallet_address} 已经有token2，余额: {balance}")
                return True
            return False
        except Exception as e:
            logger.error(f"检查token2余额失败: {str(e)}")
            return False

    def process_token(self, wallet_address, private_key, token_addr, deposit_contract, token_prefix, task):
        """处理单个代币的流程"""
        logger.info(f"\n开始处理 {token_prefix} 代币流程...")
        
        # 检查余额
        balance_status = f'{token_prefix}_balance'
        if task.status[balance_status] != TransactionStatus.COMPLETED:
            logger.info(f"正在查询 {token_prefix} 余额...")
            balance = self.bsc.get_token_balance(token_addr, wallet_address)
            if not balance or balance == 0:
                task.status[balance_status] = TransactionStatus.FAILED
                task.last_error = f"No {token_prefix} balance"
                self.save_progress()
                logger.warning(f"{token_prefix} 余额为0，跳过后续步骤")
                return False
            task.status[balance_status] = TransactionStatus.COMPLETED
            task.token_balance = balance
            self.save_progress()
            logger.success(f"{token_prefix} 余额查询完成: {balance}")
            time.sleep(random.uniform(2, 4))
        else:
            # 如果余额检查已完成但还没有token_balance，重新获取余额
            if task.token_balance is None:
                balance = self.bsc.get_token_balance(token_addr, wallet_address)
                if not balance or balance == 0:
                    logger.warning(f"{token_prefix} 余额为0，跳过后续步骤")
                    return False
                task.token_balance = balance
                self.save_progress()

        # Approve
        approve_status = f'{token_prefix}_approve'
        if task.status[approve_status] != TransactionStatus.COMPLETED:
            logger.info(f"正在进行 {token_prefix} approve...")
            tx_hash = self.bsc.approve_token(
                token_addr,
                deposit_contract,
                task.token_balance,
                private_key
            )
            if tx_hash is True:
                pass
            else:
                if not tx_hash:
                    task.status[approve_status] = TransactionStatus.FAILED
                    task.last_error = f"{token_prefix} approve failed"
                    self.save_progress()
                    logger.error(f"{token_prefix} approve 交易发送失败")
                    return False
                
                logger.info(f"{token_prefix} approve 交易已发送: {tx_hash}")
                logger.info("等待交易确认...")
                
                if not self.bsc.wait_for_transaction(tx_hash):
                    task.status[approve_status] = TransactionStatus.FAILED
                    task.last_error = f"{token_prefix} approve failed"
                    self.save_progress()
                    logger.error(f"{token_prefix} approve 交易确认失败")
                    return False
            
            task.status[approve_status] = TransactionStatus.COMPLETED
            self.save_progress()
            logger.success(f"{token_prefix} approve 完成")
            time.sleep(random.uniform(3, 6))

        # Deposit
        deposit_status = f'{token_prefix}_deposit'
        if task.status[deposit_status] != TransactionStatus.COMPLETED:
            logger.info(f"正在进行 {token_prefix} deposit...")
            tx_hash = self.bsc.deposit_token(
                deposit_contract,
                task.token_balance,
                private_key
            )
            if not tx_hash:
                task.status[deposit_status] = TransactionStatus.FAILED
                task.last_error = f"{token_prefix} deposit failed"
                self.save_progress()
                logger.error(f"{token_prefix} deposit 交易发送失败")
                return False
            
            logger.info(f"{token_prefix} deposit 交易已发送: {tx_hash}")
            logger.info("等待交易确认...")
            
            if not self.bsc.wait_for_transaction(tx_hash):
                task.status[deposit_status] = TransactionStatus.FAILED
                task.last_error = f"{token_prefix} deposit failed"
                self.save_progress()
                logger.error(f"{token_prefix} deposit 交易确认失败")
                return False
            
            task.status[deposit_status] = TransactionStatus.COMPLETED
            self.save_progress()
            logger.success(f"{token_prefix} deposit 完成")
            time.sleep(random.uniform(4, 8))

        return True

    def process_wallet(self, wallet_address, private_key, token1_addr, token2_addr, deposit1_contract, deposit2_contract):
        """处理单个钱包的完整流程"""
        logger.info(f"\n==========================================")
        logger.info(f"开始处理钱包: {wallet_address}")
        logger.info(f"==========================================")

        # 首先检查是否已经有最终token
        if self.check_final_token(wallet_address):
            logger.info(f"钱包 {wallet_address} 已完成所有步骤，跳过处理")
            return None  # 修改这里，返回None表示之前就完成了
        
        if wallet_address not in self.tasks:
            self.tasks[wallet_address] = WalletTask(wallet_address)
        
        task = self.tasks[wallet_address]
        
        try:
            # 检查BNB余额
            if task.status['bnb_check'] != TransactionStatus.COMPLETED:
                logger.info("正在检查 BNB 余额...")
                if not self.check_bnb_balance(wallet_address):
                    task.status['bnb_check'] = TransactionStatus.FAILED
                    task.last_error = "Insufficient BNB balance"
                    self.save_progress()
                    logger.error("BNB 余额不足")
                    return False
                task.status['bnb_check'] = TransactionStatus.COMPLETED
                self.save_progress()
                logger.success("BNB 余额充足")
                time.sleep(random.uniform(1, 3))

            # 检查是否已经有token2，如果有就跳过token1的处理
            has_token2 = self.check_token2_balance(wallet_address)

            if task.skip_token2 and has_token2:
                logger.info("根据之前的决策跳过token2处理")
                return None
            
            # Token1 处理流程（仅在没有token2时执行）
            if not has_token2 and not self.process_token(
                wallet_address, 
                private_key, 
                token1_addr, 
                deposit1_contract,
                'token1',
                task
            ):
                return False

            # 在完成token1后，决定是否继续处理token2
            if task.skip_token2 is None:  # 只有在没有现有决策时才做新决策
                task.skip_token2 = random.random() < 0.7  # 70%概率跳过token2
                self.save_progress()
                logger.info(f"{'决定跳过' if task.skip_token2 else '决定继续处理'} token2")

            if task.skip_token2:
                logger.info("根据之前的决策跳过token2处理")
                return True

            # 两个token之间添加额外延时
            if not has_token2:
                delay = random.uniform(5, 10)
                logger.info(f"等待 {delay:.1f} 秒后处理下一个代币...")
                time.sleep(delay)

            # Token2 处理流程
            if not self.process_token(
                wallet_address, 
                private_key, 
                token2_addr, 
                deposit2_contract,
                'token2',
                task
            ):
                return False

            logger.success(f"钱包 {wallet_address} 处理完成!")
            return True

        except Exception as e:
            task.last_error = str(e)
            logger.error(f"处理钱包 {wallet_address} 时发生错误: {str(e)}")
            self.save_progress()
            return False

    def get_incomplete_wallets(self):
        """获取未完成的钱包列表"""
        incomplete = []
        for addr, task in self.tasks.items():
            if any(status != TransactionStatus.COMPLETED for status in task.status.values()):
                incomplete.append({
                    'address': addr,
                    'status': task.status,
                    'last_error': task.last_error
                })
        return incomplete

class ProxyPool:
    def __init__(self, ip):
        self.ip = ip
        self.ports = [50004, 50005, 50006, 50007, 50008, 50009, 50010, 50011, 50012, 50013, 50014, 50015, 50016,
                      50017, 50018, 50019, 50020, 50021, 50026, 50027, 50028, 50029,
                      50030, 50031, 50032, 50033, 50034, 50035, 50042,
                      50043, 50044, 50045, 50046, 50047, 50048, 50049, 50050, 50051, 50052, 50053, 50054, 50055,
                      50056, 50057, 50058, 50059, 50060, 50061, 50062, 50063, 50064, 50065, 50066, 50067, 50068,
                      50069, 50070, 50071, 50074, 50075, 50076, 50077, 50078, 50079, 50080, 50081,
                      50082, 50083, 50084, 50085, 50086, 50087, 50088, 50089, 50090, 50091, 50092, 50093, 50094,
                      50095, 50096, 50097, 50098, 50099, 50100, 50101, 50102, 50104, 50105, 50106, 50107,
                      50108, 50109, 50110, 50111, 50112, 50113, 50114, 50115, 50116, 50117, 50119, 50120,
                      50121, 50122, 50123, 50124, 50125, 50126, 50127, 50128, 50129, 50130, 50131, 50132, 50133,
                      50134, 50135, 50136]
        self.used_ports = set()  # 记录已使用的端口
    
    def get_random_proxy(self, account_id = 0):
        if account_id == -1:
            # 如果所有端口都已使用，重置已使用端口集合
            if len(self.used_ports) >= len(self.ports):
                self.used_ports.clear()

            # 获取未使用的端口
            available_ports = [p for p in self.ports if p not in self.used_ports]
            random_port = random.choice(available_ports)
            self.used_ports.add(random_port)
        else:
            random_port = self.ports[account_id % len(self.ports)]
        return f"http://{self.ip}:{random_port}"

class AstherusBinding:
    def __init__(self, proxy_pool, wallet_manager):
        self.base_url = "https://www.asterdex.com"
        self.base_headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9",
            "clienttype": "web",
            "content-type": "application/json",
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": "\"Windows\"",
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "referrer": "https://www.asterdex.com/en/airdrop/allocation"
        }
        self.web3 = Web3()
        self.proxy_pool = proxy_pool
        self.wallet_manager = wallet_manager
        self.max_retries = 3
        self.retry_delay = 2
        self.agent_codes = [
            "5642b7",
            "FA0Dc0",
            "bb066e",
            "D0D911"
            # 添加更多代理码
        ]
        self.session = None
        self.csrf_token = None

    def generate_random_headers(self):
        """生成随机化的浏览器头"""
        chrome_versions = ["140", "139", "138", "137", "136"]
        version = random.choice(chrome_versions)
        
        # 生成随机的sentry-trace
        trace_id = uuid.uuid4().hex
        span_id = uuid.uuid4().hex[:16]
        
        headers = self.base_headers.copy()
        headers.update({
            "sec-ch-ua": f'"Chromium";v="{version}", "Not=A?Brand";v="24", "Google Chrome";v="{version}"',
            "user-agent": f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{version}.0.0.0 Safari/537.36",
            "sentry-trace": f"{trace_id}-{span_id}-1"
        })
        
        # 如果有CSRF token，添加到headers
        if self.csrf_token:
            headers["csrftoken"] = self.csrf_token
            
        return headers

    def generate_csrf_token(self, cr00_value):
        """从cr00 Cookie值生成CSRF token"""
        return hashlib.md5(cr00_value.encode()).hexdigest()

    def setup_session(self, account_id=-1):
        """设置会话和代理"""
        self.session = requests.Session()
        
        # 设置代理
        if self.proxy_pool:
            proxy = self.proxy_pool.get_random_proxy(account_id)
            proxies = {
                "http": proxy,
                "https": proxy
            }
            self.session.proxies.update(proxies)
            logger.info(f"使用代理: {proxy}")

    def make_session_request(self, method, url, json_data=None, data=None, extra_headers=None):
        """使用session发送请求"""
        headers = self.generate_random_headers()
        if extra_headers:
            headers.update(extra_headers)

        try:
            request_kwargs = {
                "method": method,
                "url": url,
                "headers": headers,
                "timeout": 10
            }
            if json_data is not None:
                request_kwargs["json"] = json_data
            if data is not None:
                request_kwargs["data"] = data

            response = self.session.request(**request_kwargs)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f"请求失败: {str(e)}")
            raise

    def make_request(self, method, url, json_data, account_id=-1):
        """
        发送请求并处理重试逻辑,失败时自动更换代理重试
        """
        retries = 0
        while retries < self.max_retries:
            # 每次重试获取新的代理
            proxy = self.proxy_pool.get_random_proxy(account_id if retries == 0 else -1)
            proxies = {
                "http": proxy,
                "https": proxy
            }
            logger.info(f"尝试使用代理: {proxy}")
            
            try:
                response = requests.request(
                    method=method,
                    url=url,
                    headers=self.headers,
                    json=json_data,
                    proxies=proxies,
                    timeout=10
                )
                response.raise_for_status()
                return response.json()
            
            except (requests.exceptions.RequestException, requests.exceptions.Timeout) as e:
                retries += 1
                if retries == self.max_retries:
                    raise Exception(f"请求失败，已重试{retries}次: {str(e)}")
                logger.warning(f"请求失败，正在使用新代理重试 ({retries}/{self.max_retries})")
                time.sleep(self.retry_delay)
                continue

    def process_wallets(self, start_index: int = 0, end_index: int = None):
        """
        批量处理钱包绑定
        :param agent_code: 代理码
        :param start_index: 起始钱包索引
        :param end_index: 结束钱包索引（不包含）
        """
        wallets = self.wallet_manager.wallets[start_index:end_index]
        
        for i, wallet in enumerate(wallets, start=start_index):
            try:
                address = wallet['evm']
                private_key = wallet['privateKey']
                
                # 随机选择一个代理码
                agent_code = random.choice(self.agent_codes)
                
                logger.info(f"\n处理钱包 {i+1}/{len(wallets)}: {address}")
                logger.info(f"使用代理码: {agent_code}")
                result = self.bind_agent_code(address, private_key, agent_code, i)
                
                if result and result.get('success'):
                    logger.success(f"钱包 {address} 绑定成功")
                else:
                    logger.error(f"钱包 {address} 绑定失败: {result}")
                
            except Exception as e:
                logger.error(f"处理钱包 {i+1} 时出错: {str(e)}")
            
            # 添加间隔，避免请求过于频繁
            time.sleep(random.uniform(30, 60))

    def check_points(self, address: str, account_id: int = -1):
        """
        检查地址的分数信息
        :param address: 钱包地址
        :param account_id: 账号ID，用于代理选择
        :return: 格式化的分数信息或None（如果请求失败）
        """
        try:
            logger.info(f"正在查询地址 {address} 的分数信息...")
            result = self.make_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/private/future/ae/point",
                {"address": address},
                account_id
            )
            
            if not result.get('success'):
                raise Exception("查询分数失败")
                
            data = result['data']
            au_info = data['auInfo']
            rh_info = data['currentEpochRhInfo']
            
            # 格式化输出信息
            info = {
                "name": data['name'],
                "au_stats": {
                    "total_au": au_info['totalAu'],
                    "au_per_hour": au_info['auPerHour'],
                    "team_boost": au_info['teamBoost'],
                    "team_total_au": au_info['teamTotalAu'],
                    "rank": au_info['rank'],
                    "sources": au_info['auSources']
                },
                "rh_stats": {
                    "epoch_id": rh_info['epochId'],
                    "total_rh": rh_info['totalRh'],
                    "current_epoch_rh": rh_info['userCurrentEpochRh'],
                    "team_boost": rh_info['teamBoost'],
                    "rank": rh_info['rank'],
                    "sources": rh_info['rhSources']
                }
            }
            
            logger.success(f"查询成功: {address}")
            logger.info(f"AU总量: {info['au_stats']['total_au']}")
            logger.info(f"每小时AU: {info['au_stats']['au_per_hour']}")
            logger.info(f"AU排名: {info['au_stats']['rank']}")
            logger.info(f"RH总量: {info['rh_stats']['total_rh']}")
            logger.info(f"RH排名: {info['rh_stats']['rank']}")
            
            return info
            
        except Exception as e:
            logger.error(f"查询分数时出错: {str(e)}")
            return None

    def bind_agent_code(self, address: str, private_key: str, agent_code: str, account_id: int = -1):
        """
        执行绑定代理码的完整流程
        """
        try:
            # 1. 检查邀请状态
            logger.info("正在检查邀请状态...")
            check_result = self.make_request(
                "POST", 
                f"{self.base_url}/bapi/futures/v1/public/future/ae/invited/check",
                {"address": address},
                account_id
            )
            if not check_result.get('success'):
                raise Exception("Check invitation failed")
            
            # 如果data为true说明已经绑定过，直接返回
            if check_result.get('data') == True:
                logger.info("该地址已经绑定过代理码，跳过后续步骤")
                return {"success": True, "message": "Already bound"}
                
            logger.info("邀请状态检查完成")
            time.sleep(random.uniform(2, 4))

            # 2. 获取nonce
            logger.info("正在获取nonce...")
            nonce_result = self.make_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/public/future/web3/get-nonce",
                {
                    "sourceAddr": address,
                    "type": "BIND_AGENT_CODE"
                },
                account_id
            )
            if not nonce_result.get('success'):
                raise Exception("Get nonce failed")
            
            nonce = nonce_result['data']['nonce']
            logger.info(f"获取nonce成功: {nonce}")
            time.sleep(random.uniform(3, 5))
            
            # 3. 生成签名消息
            logger.info("正在生成签名...")
            message = f"You are signing into Astherus {nonce}"
            message_hash = self.web3.eth.account.sign_message(
                encode_defunct(text=message),
                private_key=private_key
            )
            signature = message_hash.signature.hex()
            logger.info("签名生成完成")
            time.sleep(random.uniform(2.5, 4.5))

            # 4. 发送绑定请求
            logger.info("正在发送绑定请求...")
            bind_result = self.make_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/public/future/ae/agentCode/bind",
                {
                    "address": address,
                    "agentCode": agent_code,
                    "network": "EVM",
                    "message": message,
                    "signature": signature
                },
                account_id
            )
            logger.info("绑定请求已发送")
            time.sleep(random.uniform(3, 6))
            
            return bind_result

        except Exception as e:
            logger.error(f"绑定过程出错: {str(e)}")
            return None

    def airdrop_login_process(self, address: str, private_key: str, account_id: int = -1):
        """
        执行空投查询的完整登录流程
        1. 获取nonce
        2. 登录
        3. 保存账户管理信息
        4. 认证检查
        """
        try:
            # 设置会话
            self.setup_session(account_id)
            
            # 1. 获取nonce
            logger.info("正在获取nonce...")
            nonce_result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/public/future/web3/get-nonce",
                {
                    "sourceAddr": address,
                    "type": "LOGIN"
                }
            )
            if not nonce_result.get('success'):
                raise Exception("Get nonce failed")
            
            nonce = nonce_result['data']['nonce']
            logger.info(f"获取nonce成功: {nonce}")
            time.sleep(random.uniform(2, 4))
            
            # 2. 生成签名并登录
            logger.info("正在生成签名...")
            message = f"You are signing into Astherus {nonce}"
            message_hash = self.web3.eth.account.sign_message(
                encode_defunct(text=message),
                private_key=private_key
            )
            signature = message_hash.signature.hex()
            logger.info("签名生成完成")
            time.sleep(random.uniform(2, 4))

            # 3. 发送登录请求
            logger.info("正在发送登录请求...")
            login_result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/public/future/web3/ae/login",
                {
                    "signature": signature,
                    "sourceAddr": address,
                    "chainId": 56
                }
            )
            
            if not login_result.get('success'):
                raise Exception("Login failed")
                
            logger.info("登录成功")
            time.sleep(random.uniform(2, 4))
            
            # 4. 获取并设置CSRF token
            cr00_value = self.session.cookies.get('cr00')
            if not cr00_value:
                raise Exception("No cr00 cookie found")
                
            self.csrf_token = self.generate_csrf_token(cr00_value)
            logger.info(f"CSRF token生成成功: {self.csrf_token}")
            time.sleep(random.uniform(1, 3))
            
            # 5. 保存账户管理信息
            logger.info("正在保存账户管理信息...")
            save_result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/public/future/account/management/save",
                {
                    "source": "https://t.co/",
                    "brokerCode": "as",
                    "agentCode": "",
                    "product": "v1",
                    "eventType": 3,
                    "url": "/en/airdrop/allocation",
                    "utmSource": "",
                    "utmMedium": "",
                    "utmCampaign": ""
                }
            )
            
            if not save_result.get('success'):
                raise Exception("Save management info failed")
                
            logger.info("账户管理信息保存成功")
            time.sleep(random.uniform(2, 4))
            
            # 6. 认证检查
            logger.info("正在进行认证检查...")
            auth_result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/accounts/v1/public/authcenter/auth",
                {}
            )
            
            if not auth_result.get('success'):
                raise Exception("Auth check failed")
                
            logger.info("认证检查成功")
            time.sleep(random.uniform(1, 3))
            
            return True

        except Exception as e:
            logger.error(f"登录流程出错: {str(e)}")
            return False

    def get_airdrop_info(self, address: str):
        """
        查询空投信息
        """
        try:
            logger.info(f"正在查询地址 {address} 的空投信息...")
            result = self.make_session_request(
                "GET",
                f"{self.base_url}/bapi/futures/v1/private/future/web3/airdrop"
            )
            
            if not result.get('success'):
                raise Exception("Get airdrop info failed")
                
            data = result['data']
            if data:
                logger.success(f"查询成功 - 地址: {address}")
                logger.info(f"空投ID: {data.get('id')}")
                logger.info(f"用户ID: {data.get('futureUid')}")
                logger.info(f"金额: {data.get('amount')} {data.get('asset')}")
                logger.info(f"状态: {data.get('transferStatus')}")
                return data
            else:
                logger.warning(f"地址 {address} 没有空投信息")
                return None
                
        except Exception as e:
            logger.error(f"查询空投信息时出错: {str(e)}")
            return None

    def _should_claim_airdrop(self, info):
        """判断是否需要领取空投"""
        if not info:
            return False

        try:
            amount = float(info.get("amount", 0) or 0)
        except (TypeError, ValueError):
            amount = 0

        if amount <= 0:
            return False

        claimed_time = info.get("claimedTime")
        if claimed_time not in (None, 0, "0", ""):
            return False

        return True
            
    def collect_tokens(self, wallet_address: str, private_key: str):
        """
        归集指定地址的代币到目标地址
        """
        try:
            # 配置
            target_address = "你的地址"  # 归集到的目标地址
            token_addresses = {
                "TOKEN1": "0x917AF46B3C3c6e1Bb7286B9F59637Fb7C65851Fb",
                "TOKEN2": "0x5A110fC00474038f6c02E89C707D638602EA44B5",
                "USDT": "0x55d398326f99059fF775485246999027B3197955"
            }
            
            logger.info(f"\n开始归集钱包: {wallet_address}")
            bsc = BscTransaction()  # 创建BSC交易实例
            
            # 转换所有地址为checksum格式
            target_address = bsc.web3.to_checksum_address(target_address)
            wallet_address = bsc.web3.to_checksum_address(wallet_address)
            token_addresses = {k: bsc.web3.to_checksum_address(v) for k, v in token_addresses.items()}
            
            # 检查并转移代币
            for token_name, token_address in token_addresses.items():
                try:
                    # 查询代币余额
                    balance = bsc.get_token_balance(token_address, wallet_address)
                    if balance and balance > 0:
                        logger.info(f"{token_name}余额: {balance}")
                        
                        # ERC20代币转账数据
                        contract = bsc.web3.eth.contract(
                            address=token_address,
                            abi=[{
                                "constant": False,
                                "inputs": [
                                    {"name": "_to", "type": "address"},
                                    {"name": "_value", "type": "uint256"}
                                ],
                                "name": "transfer",
                                "outputs": [{"name": "", "type": "bool"}],
                                "type": "function"
                            }]
                        )
                        
                        # 构建交易
                        tx = contract.functions.transfer(
                            target_address,
                            balance
                        ).build_transaction({
                            'from': wallet_address,
                            'nonce': bsc.web3.eth.get_transaction_count(wallet_address),
                            'gas': 100000,
                            'maxFeePerGas': bsc.web3.to_wei('0.101', 'gwei'),  # base fee + priority fee
                            'maxPriorityFeePerGas': bsc.web3.to_wei('0.101', 'gwei'),
                            'chainId': 56
                        })
                        
                        # 签名并发送交易
                        signed_tx = bsc.web3.eth.account.sign_transaction(tx, private_key)
                        tx_hash = bsc.web3.eth.send_raw_transaction(signed_tx.rawTransaction)
                        
                        # 等待交易确认
                        logger.info(f"正在归集{token_name}，交易哈希: {bsc.web3.to_hex(tx_hash)}")
                        bsc.wait_for_transaction(tx_hash)
                        logger.success(f"{token_name}归集完成")
                        
                except Exception as e:
                    logger.error(f"归集{token_name}时出错: {str(e)}")
                
                time.sleep(random.uniform(3, 6))  # 添加随机延迟
            
            # 最后转移剩余的BNB
            try:
                balance = bsc.web3.eth.get_balance(wallet_address)
                if balance > 0:
                    # 预留一些gas费用
                    gas_reserve = bsc.web3.to_wei('0.0000035', 'ether')  # 预留0.000003 BNB作为gas
                    if balance > gas_reserve:
                        amount_to_send = balance - gas_reserve
                        
                        # 构建BNB转账交易
                        tx = {
                            'nonce': bsc.web3.eth.get_transaction_count(wallet_address),
                            'to': target_address,
                            'value': amount_to_send,
                            'gas': 21000,
                            'maxFeePerGas': bsc.web3.to_wei('0.101', 'gwei'),
                            'maxPriorityFeePerGas': bsc.web3.to_wei('0.101', 'gwei'),
                            'chainId': 56
                        }
                        
                        # 签名并发送交易
                        signed_tx = bsc.web3.eth.account.sign_transaction(tx, private_key)
                        tx_hash = bsc.web3.eth.send_raw_transaction(signed_tx.rawTransaction)
                        
                        # 等待交易确认
                        logger.info(f"正在归集BNB，交易哈希: {bsc.web3.to_hex(tx_hash)}")
                        bsc.wait_for_transaction(tx_hash)
                        logger.success("BNB归集完成")
                
            except Exception as e:
                logger.error(f"归集BNB时出错: {str(e)}")
            
            logger.success(f"钱包 {wallet_address} 归集完成！")
            return True
            
        except Exception as e:
            logger.error(f"归集过程出错: {str(e)}")
            return False

    def get_balance(self):
        """
        获取账户余额
        """
        try:
            result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/spot/v3/private/spot/asset-service/asset/get-user-asset",
                {"needBtcValue": True, "needUsdValue": True}
            )
            if not result.get("success"):
                raise Exception("获取余额失败")
            logger.info(f"余额信息: {result}")
            return result
        except Exception as e:
            logger.error(f"获取余额失败: {str(e)}")
            return None

    def sign_withdraw_message(self, private_key: str, amount: str, address: str, nonce: int):
        """
        生成提款签名
        """
        message = {
            "type": "Withdraw",
            "destination": address,
            "destination Chain": "BSC",
            "aster chain": "Mainnet",
            "token": "USDT",
            "amount": amount,
            "fee": "0.1",
            "nonce": nonce
        }
        
        # 使用web3.py签名EIP712消息
        from eth_account.messages import encode_typed_data
        
        domain = {
            "name": "Aster",
            "version": "1",
            "chainId": 56,
            "verifyingContract": "0x0000000000000000000000000000000000000000"
        }
        
        types = {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"}
            ],
            "Action": [
                {"name": "type", "type": "string"},
                {"name": "destination", "type": "address"},
                {"name": "destination Chain", "type": "string"},
                {"name": "token", "type": "string"},
                {"name": "amount", "type": "string"},
                {"name": "fee", "type": "string"},
                {"name": "nonce", "type": "uint256"},
                {"name": "aster chain", "type": "string"},
            ]
        }
        
        structured_data = {
            "types": types,
            "primaryType": "Action",
            "domain": domain,
            "message": message
        }
        
        # 签名
        signed_message = self.web3.eth.account.sign_typed_data(
            private_key=private_key,
            # domain_data=domain,
            # message_types=types,
            # message_data=message,
            full_message=structured_data
        )
        
        return signed_message.signature.hex()

    def withdraw_usdt(self, private_key: str, address: str, amount: str):
        """
        提取USDT到指定地址
        :param private_key: 私钥
        :param address: 提款地址
        :param amount: 提款金额
        """
        try:
            # 生成nonce
            nonce = int(time.time() * 1000000)
            
            # 生成签名
            signature = self.sign_withdraw_message(private_key, amount, address, nonce)
            
            # 发送提款请求
            result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/private/future/aster/user-withdraw",
                {
                    "amount": amount,
                    "receiver": address,
                    "currency": "USDT",
                    "chainId": 56,
                    "network": "EVM",
                    "fee": "0.1",
                    "nonce": nonce,
                    "userSignature": signature,
                    "accountType": "spot"
                }
            )
            
            if not result.get("success"):
                raise Exception(f"提款失败: {result.get('message', 'Unknown error')}")
                
            logger.success(f"提款请求成功: {result}")
            return result
            
        except Exception as e:
            logger.error(f"提款失败: {str(e)}")
            return None

    def sell_aster(self, quantity: str):
        """
        卖出ASTER
        :param quantity: 卖出数量
        """
        try:
            result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/spot/v1/private/spot/mbxgateway/order/place",
                {
                    "symbol": "ASTERUSDT",
                    "side": "SELL",
                    "type": "MARKET",
                    "quantity": str(quantity)
                }
            )
            if not result.get("success"):
                raise Exception("卖出ASTER失败")
            logger.info(f"卖出结果: {result}")
            return result
        except Exception as e:
            logger.error(f"卖出ASTER失败: {str(e)}")
            return None

    def check_and_sell_aster(self, address: str, min_aster: float = 0.01):
        """
        检查并卖出ASTER
        :param address: 钱包地址
        :param min_aster: 最小卖出数量
        """
        try:
            # 1. 获取余额
            balance_info = self.get_balance()
            logger.info(f"当前余额: {balance_info}")
            if not balance_info or not balance_info.get('data'):
                return None

            # 找到ASTER资产
            aster = next((x for x in balance_info['data'] if x['asset'] == 'ASTER'), None)
            if not aster or float(aster['free']) < min_aster:
                logger.info(f"ASTER余额不足: {aster['free'] if aster else 0}")
                return None

            qty = float(aster['free'])
            logger.info(f"准备卖出ASTER: {qty}")

            # 2. 卖出ASTER
            sell_result = self.sell_aster(qty)
            logger.info(f"卖出交易结果: {sell_result}")

            # 3. 卖出后再次检查余额
            time.sleep(random.uniform(2, 4))
            after_balance = self.get_balance()
            logger.info(f"卖出后余额: {after_balance}")

            return {
                "before_balance": balance_info,
                "sell_result": sell_result,
                "after_balance": after_balance
            }

        except Exception as e:
            logger.error(f"检查并卖出ASTER失败: {str(e)}")
            return None

    def claim_airdrop(self, address: str):
        """领取空投"""
        logger.info("检测到可领取空投，正在发送领取请求...")
        try:
            result = self.make_session_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/private/future/web3/airdrop/claim",
                data="",
                extra_headers={"content-type": "application/x-www-form-urlencoded"}
            )
            if result.get("success"):
                logger.success(f"领取空投成功 - 地址: {address}")
            else:
                logger.error(f"领取空投失败: {result.get('message') or result.get('code')}")
            return result
        except Exception as e:
            logger.error(f"领取空投时出错: {str(e)}")
            return None

    def check_airdrop_for_wallet(self, address: str, private_key: str, account_id: int = -1):
        """
        对单个钱包执行完整的空投查询流程
        """
        logger.info(f"\n==========================================")
        logger.info(f"开始查询钱包空投: {address}")
        logger.info(f"==========================================")
        
        try:
            # 1. 登录流程
            if not self.airdrop_login_process(address, private_key, account_id):
                logger.error(f"钱包 {address} 登录失败")
                return None
                
            # 2. 查询空投信息
            airdrop_info = self.get_airdrop_info(address)
            if not airdrop_info:
                return None

            result_info = dict(airdrop_info)

            if self._should_claim_airdrop(airdrop_info):
                logger.info("检测到未领取的空投，准备领取...")
                claim_response = self.claim_airdrop(address)
                result_info["_claimAttempted"] = True

                if claim_response and claim_response.get("success"):
                    result_info["_claimSuccess"] = True
                    time.sleep(random.uniform(2, 4))
                    updated_info = self.get_airdrop_info(address)
                    if updated_info:
                        result_info.update(updated_info)
                else:
                    result_info["_claimSuccess"] = False
                    if isinstance(claim_response, dict):
                        result_info["_claimError"] = claim_response.get("message") or claim_response.get("code")
                    else:
                        result_info["_claimError"] = "request_failed"
            else:
                result_info["_claimAttempted"] = False
                if result_info.get("claimedTime") not in (None, 0, "0", ""):
                    logger.info("空投已领取，无需再次领取")
                else:
                    logger.info("空投金额为0，跳过领取步骤")

            return result_info
            
        except Exception as e:
            logger.error(f"查询钱包 {address} 空投时出错: {str(e)}")
            return None
        finally:
            # 清理session
            if self.session:
                self.session.close()
                self.session = None
                self.csrf_token = None

    def batch_check_airdrops(self, start_index: int = 0, end_index: int = None, save_results: bool = True):
        """
        批量查询钱包空投
        """
        import json
        from datetime import datetime
        
        wallets = self.wallet_manager.wallets[start_index:end_index]
        results = {}
        
        for i, wallet in enumerate(wallets):
            try:
                address = wallet['evm']
                private_key = wallet['privateKey']
                
                logger.info(f"\n处理钱包 {i+1}/{len(wallets)}: {address}")
                result = self.check_airdrop_for_wallet(address, private_key, i)
                
                if result:
                    results[address] = result
                    logger.success(f"钱包 {address} 查询成功")
                else:
                    results[address] = None
                    logger.warning(f"钱包 {address} 没有空投或查询失败")
                
            except Exception as e:
                logger.error(f"处理钱包 {i+1} 时出错: {str(e)}")
                results[wallet['evm']] = None
            
            # 添加间隔，避免请求过于频繁
            if i < len(wallets) - 1:
                delay = random.uniform(1, 3)
                logger.info(f"等待 {delay:.1f} 秒后处理下一个钱包...")
                time.sleep(delay)
        
        # 统计和保存结果
        if save_results:
            self._save_airdrop_results(results, start_index, end_index)
        
        return results

    def _save_airdrop_results(self, results, start_index, end_index):
        """保存空投查询结果并进行统计"""
        import json
        from datetime import datetime
        
        # 统计结果
        total = len(results)
        successful = len([r for r in results.values() if r is not None])
        
        # 筛选有空投的钱包和统计空投总数
        airdrop_wallets = []
        total_airdrop_amount = 0
        
        for address, result in results.items():
            if result and result.get('amount'):
                amount = float(result['amount'])
                total_airdrop_amount += amount
                
                airdrop_wallets.append({
                    "address": address,
                    "id": result.get('id'),
                    "futureUid": result.get('futureUid'), 
                    "amount": amount,
                    "asset": result.get('asset', 'ASTER'),
                    "transferStatus": result.get('transferStatus', 'UNKNOWN'),
                    "claimedTime": result.get('claimedTime'),
                    "transferTime": result.get('transferTime')
                })
        
        # 输出统计信息
        logger.info(f"\n=== 空投批量查询统计 ===")
        logger.info(f"查询范围: 钱包 {start_index+1} 到 {(end_index or len(self.wallet_manager.wallets))}")
        logger.info(f"总查询钱包数: {total}")
        logger.info(f"查询成功: {successful}")
        logger.info(f"有空投的钱包数: {len(airdrop_wallets)}")
        logger.info(f"空投总金额: {total_airdrop_amount:.8f} ASTER")
        
        if airdrop_wallets:
            logger.info(f"平均空投金额: {total_airdrop_amount/len(airdrop_wallets):.8f} ASTER")
        
        # 将有空投的钱包单独保存到文件
        if airdrop_wallets:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            airdrop_file = f"airdrop_wallets_{timestamp}.json"
            airdrop_data = {
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "query_range": {
                    "start_index": start_index,
                    "end_index": end_index,
                    "total_wallets": len(self.wallet_manager.wallets)
                },
                "summary": {
                    "total_wallets_with_airdrop": len(airdrop_wallets),
                    "total_airdrop_amount": total_airdrop_amount,
                    "average_amount": total_airdrop_amount / len(airdrop_wallets),
                    "asset": "ASTER"
                },
                "wallets": airdrop_wallets
            }
            
            with open(airdrop_file, 'w', encoding='utf-8') as f:
                json.dump(airdrop_data, f, indent=2, ensure_ascii=False)
                
            logger.success(f"有空投的钱包信息已保存至: {airdrop_file}")
            
            # 打印有空投的钱包地址列表
            logger.info(f"\n=== 有空投的钱包地址 ===")
            for wallet in airdrop_wallets:
                logger.info(f"{wallet['address']}: {wallet['amount']} {wallet['asset']}")
                
            # 生成简单的地址列表文件
            address_file = f"airdrop_addresses_{timestamp}.txt"
            with open(address_file, 'w', encoding='utf-8') as f:
                for wallet in airdrop_wallets:
                    f.write(f"{wallet['address']}\n")
            logger.info(f"有空投的钱包地址列表已保存至: {address_file}")
        else:
            logger.warning("没有发现有空投的钱包")
        
        # 保存完整结果
        complete_file = f"complete_airdrop_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        complete_data = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "query_range": {
                "start_index": start_index,
                "end_index": end_index,
                "total_wallets": len(self.wallet_manager.wallets)
            },
            "statistics": {
                "total_queried": total,
                "successful_queries": successful,
                "wallets_with_airdrop": len(airdrop_wallets),
                "total_airdrop_amount": total_airdrop_amount,
                "average_amount": total_airdrop_amount / len(airdrop_wallets) if airdrop_wallets else 0
            },
            "all_results": results
        }
        
        with open(complete_file, 'w', encoding='utf-8') as f:
            json.dump(complete_data, f, indent=2, ensure_ascii=False)
            
        logger.info(f"完整查询结果已保存至: {complete_file}")
        
    def test_collect_all_tokens(self, start_index: int = 0, end_index: int = None):
        """
        批量归集代币
        :param start_index: 起始钱包索引
        :param end_index: 结束钱包索引（不包含）
        """
        wallets = self.wallet_manager.wallets[start_index:end_index]
        total_wallets = len(wallets)
        
        # 创建结果记录
        results = []
        success_count = 0
        failed_count = 0
        total_collected = defaultdict(int)
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        collection_file = f"collection_results_{timestamp}.json"
        
        logger.info(f"\n开始批量归集代币，总计 {total_wallets} 个钱包")
        logger.info(f"处理范围: {start_index} - {end_index if end_index else '末尾'}")
        
        for i, wallet in enumerate(wallets, start=1):
            wallet_result = {
                "address": wallet['evm'],
                "status": "pending",
                "tokens_collected": {},
                "error": None
            }
            
            try:
                logger.info(f"\n处理钱包 [{i}/{total_wallets}]: {wallet['evm']}")
                
                # 归集代币
                success = self.collect_tokens(wallet['evm'], wallet['privateKey'])
                
                if success:
                    wallet_result["status"] = "success"
                    success_count += 1
                else:
                    wallet_result["status"] = "failed"
                    failed_count += 1
                    wallet_result["error"] = "Collection failed"
                
            except Exception as e:
                error_msg = str(e)
                logger.error(f"处理钱包时发生错误: {error_msg}")
                wallet_result["status"] = "failed"
                wallet_result["error"] = error_msg
                failed_count += 1
            
            results.append(wallet_result)
            
            # 定期保存结果
            if i % 5 == 0 or i == total_wallets:
                collection_data = {
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "query_range": {
                        "start_index": start_index,
                        "end_index": end_index,
                        "total_wallets": total_wallets
                    },
                    "summary": {
                        "processed_wallets": i,
                        "success_count": success_count,
                        "failed_count": failed_count,
                        "success_rate": f"{(success_count / i * 100):.2f}%"
                    },
                    "wallets": results
                }
                
                with open(collection_file, 'w', encoding='utf-8') as f:
                    json.dump(collection_data, f, indent=2, ensure_ascii=False)
            
            # 添加随机延迟
            if i < total_wallets:
                delay = random.uniform(5, 10)
                logger.info(f"等待 {delay:.1f} 秒处理下一个钱包...")
                time.sleep(delay)
        
        # 打印最终统计
        logger.info("\n归集完成！统计信息：")
        logger.info(f"总处理钱包数: {total_wallets}")
        logger.info(f"成功数量: {success_count}")
        logger.info(f"失败数量: {failed_count}")
        logger.info(f"成功率: {(success_count / total_wallets * 100):.2f}%")
        logger.info(f"详细结果已保存至: {collection_file}")
        
    def login_process(self, address: str, private_key: str, agent_code: str, account_id: int = -1):
        """
        执行登录流程
        """
        try:
            # 2. 获取nonce
            logger.info("正在获取nonce...")
            nonce_result = self.make_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/public/future/web3/get-nonce",
                {
                    "sourceAddr": address,
                    "type": "BIND_AGENT_CODE"
                },
                account_id
            )
            if not nonce_result.get('success'):
                raise Exception("Get nonce failed")
            
            nonce = nonce_result['data']['nonce']
            logger.info(f"获取nonce成功: {nonce}")
            time.sleep(random.uniform(3, 5))
            
            # 3. 生成签名消息
            logger.info("正在生成签名...")
            message = f"You are signing into Astherus {nonce}"
            message_hash = self.web3.eth.account.sign_message(
                encode_defunct(text=message),
                private_key=private_key
            )
            signature = message_hash.signature.hex()
            logger.info("签名生成完成")
            time.sleep(random.uniform(2.5, 4.5))

            # 4. 发送绑定请求
            logger.info("正在发送绑定请求...")
            bind_result = self.make_request(
                "POST",
                f"{self.base_url}/bapi/futures/v1/public/future/ae/agentCode/bind",
                {
                    "address": address,
                    "agentCode": agent_code,
                    "network": "EVM",
                    "message": message,
                    "signature": signature
                },
                account_id
            )
            logger.info("绑定请求已发送")
            time.sleep(random.uniform(3, 6))
            
            return bind_result

        except Exception as e:
            logger.error(f"绑定过程出错: {str(e)}")
            return None

# # 使用示例
# if __name__ == "__main__":
#     # 初始化
#     WALLETS_DIR = "../usdf-new-keys"  # 钱包JSON文件所在目录
    
#     proxy_pool = ProxyPool("127.0.0.1")
#     wallet_manager = WalletManager(WALLETS_DIR)
#     astherus = AstherusBinding(proxy_pool, wallet_manager)
    
#     # 处理所有钱包
#     astherus.process_wallets(
#         start_index=0,  # 从第一个钱包开始
#         end_index=None  # 处理到最后一个钱包
#     )

# 使用示例:
# if __name__ == "__main__":
#     import json
#     from datetime import datetime
    
#     WALLETS_DIR = "../usdf-keys"
#     OUTPUT_FILE = "au_results.json"
#     MAX_RETRIES = 3
    
#     # Initialize
#     proxy_pool = ProxyPool("127.0.0.1")
#     wallet_manager = WalletManager(WALLETS_DIR)
#     astherus = AstherusBinding(proxy_pool, wallet_manager)
    
#     # Track results and stats
#     results = {}
#     stats = {
#         "total_au": 0,
#         "ranges": {
#             "0-1k": 0,
#             "1k-10k": 0,
#             "10k-100k": 0,
#             "100k+": 0
#         },
#         "failed_addresses": []
#     }
    
#     def save_results():
#         data = {
#             "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
#             "total_wallets": len(wallet_manager.wallets),
#             "processed_wallets": len(results),
#             "statistics": stats,
#             "wallet_results": results
#         }
#         with open(OUTPUT_FILE, 'w') as f:
#             json.dump(data, f, indent=2)
    
#     def update_stats(address, result):
#         au = result['au_stats']['total_au']
#         stats["total_au"] += au
        
#         if au < 1000:
#             stats["ranges"]["0-1k"] += 1
#         elif au < 10000:
#             stats["ranges"]["1k-10k"] += 1
#         elif au < 100000:
#             stats["ranges"]["10k-100k"] += 1
#         else:
#             stats["ranges"]["100k+"] += 1
    
#     # Process wallets
#     for i, wallet in enumerate(wallet_manager.wallets):
#         address = wallet['evm']
#         success = False
        
#         # Try up to MAX_RETRIES times
#         for attempt in range(MAX_RETRIES):
#             if attempt > 0:
#                 logger.info(f"重试 {attempt+1}/{MAX_RETRIES}: {address}")
#                 time.sleep(random.uniform(5, 8))
                
#             result = astherus.check_points(address, i)
#             if result:
#                 results[address] = result
#                 update_stats(address, result)
#                 success = True
#                 logger.success(f"钱包 {i+1}/{len(wallet_manager.wallets)} 查询成功")
#                 break
                
#             logger.warning(f"查询失败，尝试次数 {attempt+1}/{MAX_RETRIES}")
        
#         if not success:
#             stats["failed_addresses"].append(address)
#             logger.error(f"钱包查询失败: {address}")
        
#         # Save after each wallet
#         save_results()
#         time.sleep(random.uniform(3, 5))
    
#     # Final statistics
#     logger.info("\n=== 统计信息 ===")
#     logger.info(f"总钱包数: {len(wallet_manager.wallets)}")
#     logger.info(f"查询成功: {len(results)}")
#     logger.info(f"查询失败: {len(stats['failed_addresses'])}")
#     logger.info(f"总AU: {stats['total_au']:,}")
    
#     if len(results) > 0:
#         logger.info(f"平均AU: {stats['total_au']/len(results):,.2f}")
        
#     logger.info("\nAU分布:")
#     for range_name, count in stats["ranges"].items():
#         if len(results) > 0:
#             percentage = (count / len(results)) * 100
#             logger.info(f"{range_name}: {count} 个钱包 ({percentage:.1f}%)")
    
#     logger.info(f"\n结果已保存至: {OUTPUT_FILE}")

# 空投查询功能使用示例
def test_airdrop_check():
    """测试空投查询功能"""
    import json
    from datetime import datetime
    
    # proxy_pool = ProxyPool("127.0.0.1")
    WALLETS_DIR = "../usdf-keys"  # 钱包JSON文件所在目录
    
    wallet_manager = WalletManager(WALLETS_DIR)
    astherus = AstherusBinding(None, wallet_manager)
    
    # 批量查询空投（前5个钱包）
    results = astherus.batch_check_airdrops(start_index=188, end_index=500)
    
    # 统计结果
    total = len(results)
    successful = len([r for r in results.values() if r is not None])
    
    # 筛选有空投的钱包和统计空投总数
    airdrop_wallets = []
    total_airdrop_amount = 0
    
    for address, result in results.items():
        if result and result.get('amount'):
            amount = float(result['amount'])
            total_airdrop_amount += amount
            
            airdrop_wallets.append({
                "address": address,
                "id": result.get('id'),
                "futureUid": result.get('futureUid'), 
                "amount": amount,
                "asset": result.get('asset', 'ASTER'),
                "transferStatus": result.get('transferStatus', 'UNKNOWN'),
                "claimedTime": result.get('claimedTime'),
                "transferTime": result.get('transferTime')
            })
    
    # 输出统计信息
    logger.info(f"\n=== 空投查询统计 ===")
    logger.info(f"总查询钱包数: {total}")
    logger.info(f"查询成功: {successful}")
    logger.info(f"有空投的钱包数: {len(airdrop_wallets)}")
    logger.info(f"空投总金额: {total_airdrop_amount:.8f} ASTER")
    
    if airdrop_wallets:
        logger.info(f"平均空投金额: {total_airdrop_amount/len(airdrop_wallets):.8f} ASTER")
    
    # 将有空投的钱包单独保存到文件
    if airdrop_wallets:
        airdrop_file = "airdrop_wallets.json"
        airdrop_data = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "summary": {
                "total_wallets_with_airdrop": len(airdrop_wallets),
                "total_airdrop_amount": total_airdrop_amount,
                "average_amount": total_airdrop_amount / len(airdrop_wallets),
                "asset": "ASTER"
            },
            "wallets": airdrop_wallets
        }
        
        with open(airdrop_file, 'w') as f:
            json.dump(airdrop_data, f, indent=2, ensure_ascii=False)
            
        logger.success(f"有空投的钱包信息已保存至: {airdrop_file}")
        
        # 打印有空投的钱包地址列表
        logger.info(f"\n=== 有空投的钱包地址 ===")
        for wallet in airdrop_wallets:
            logger.info(f"{wallet['address']}: {wallet['amount']} {wallet['asset']}")
    else:
        logger.warning("没有发现有空投的钱包")
    
    # 保存完整结果
    complete_file = "complete_airdrop_results.json"
    complete_data = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "statistics": {
            "total_queried": total,
            "successful_queries": successful,
            "wallets_with_airdrop": len(airdrop_wallets),
            "total_airdrop_amount": total_airdrop_amount,
            "average_amount": total_airdrop_amount / len(airdrop_wallets) if airdrop_wallets else 0
        },
        "all_results": results
    }
    
    with open(complete_file, 'w') as f:
        json.dump(complete_data, f, indent=2, ensure_ascii=False)
        
    logger.info(f"完整查询结果已保存至: {complete_file}")
    
    return results

# if __name__ == "__main__":
#     # 取消注释下面这行来运行空投查询测试
#     test_airdrop_check()
    
    # proxy_pool = ProxyPool("127.0.0.1")
    # WALLETS_DIR = "../usdf-new-keys"  # 钱包JSON文件所在目录
    
    # wallet_manager = WalletManager(WALLETS_DIR)
    # tx_manager = TransactionManager(proxy_pool)
    # start_index = 0
    # end_index = None

    # wallets = wallet_manager.wallets[start_index:end_index]
    
    # for i, wallet in enumerate(wallets, start=start_index):
    #     address = [
    #     ]
    #     if wallet['evm'] not in address:
    #         continue
    #     result = tx_manager.process_wallet(
    #         wallet_address=wallet['evm'],
    #         private_key=wallet['privateKey'], 
    #         token1_addr="0x55d398326f99059fF775485246999027B3197955",
    #         token2_addr="0x5A110fC00474038f6c02E89C707D638602EA44B5",
    #         deposit1_contract="0xC271fc70dD9E678ac1AB632f797894fe4BE2C345",
    #         deposit2_contract="0xdB57a53C428a9faFcbFefFB6dd80d0f427543695"
    #     )
        
    #     # 如果返回值是None，说明是之前就完成的（在process_wallet开始时就检测到完成并返回）
    #     if result is None:
    #         logger.info("钱包之前已完成，继续处理下一个钱包")
    #         continue
            
    #     # 其他情况（包括刚刚完成True和失败False）都需要等待
    #     delay = random.uniform(80, 150)
    #     logger.info(f"等待 {delay:.1f} 秒后处理下一个钱包...")
    #     time.sleep(delay)

# def check_all_balances():
#     # Initialize
#     WALLETS_DIR = "../usdf-new-keys"
#     wallet_manager = WalletManager(WALLETS_DIR)
#     bsc = BscTransaction()
    
#     # Token addresses
#     tokens = {
#         "token1": "0x55d398326f99059fF775485246999027B3197955",  # USDT
#         "token2": "0x5A110fC00474038f6c02E89C707D638602EA44B5",  # USDF
#         "token3": "0x917AF46B3C3c6e1Bb7286B9F59637Fb7C65851Fb"   # asUSDF
#     }
    
#     # Statistics
#     stats = defaultdict(int)
#     wallets_with_tokens = defaultdict(list)
#     no_token1_addresses = []
    
#     logger.info(f"开始检查 {len(wallet_manager.wallets)} 个钱包的代币余额...")
    
#     total_wallets = len(wallet_manager.wallets)
#     for idx, wallet in enumerate(wallet_manager.wallets, start=1):
#         address = wallet['evm']
#         has_tokens = []
#         logger.info(f"正在检查钱包 {idx}/{total_wallets}: {address}")
        
#         # Check each token
#         for token_name, token_addr in tokens.items():
#             balance = bsc.get_token_balance(token_addr, address)
#             if balance and balance > 0:
#                 has_tokens.append(token_name)
#                 wallets_with_tokens[token_name].append(address)
#                 logger.info(f"钱包 {address} 有 {token_name} 余额: {balance}")
#             else:
#                 logger.info(f"钱包 {address} 没有 {token_name} 余额")
                
#         # Update statistics
#         if has_tokens:
#             stats[",".join(has_tokens)] += 1
            
#         # Track addresses missing token1
#         if "token1" in has_tokens:
#             no_token1_addresses.append(address)
#         time.sleep(0.5)
    
#     # Print summary
#     logger.info("\n=== Token Balance Summary ===")
#     total_wallets = len(wallet_manager.wallets)
#     logger.info(f"Total wallets checked: {total_wallets}")
#     logger.info(f"\nToken counts:")
#     logger.info(f"Token1 (USDT): {len(wallets_with_tokens['token1'])} wallets")
#     logger.info(f"Token2 (USDF): {len(wallets_with_tokens['token2'])} wallets")
#     logger.info(f"Token3 (asUSDF): {len(wallets_with_tokens['token3'])} wallets")
    
#     logger.info(f"\nToken combinations:")
#     for combo, count in stats.items():
#         logger.info(f"Has {combo}: {count} wallets")
    
#     if no_token1_addresses:
#         logger.info(f"\n=== {len(no_token1_addresses)} Addresses Missing Token1 ===")
#         for addr in no_token1_addresses:
#             logger.info(addr)

# 空投查询使用示例:
# if __name__ == "__main__":
#     import json
#     from datetime import datetime
    
#     WALLETS_DIR = "../usdf-keys"
#     OUTPUT_FILE = "airdrop_results.json"
    
#     # Initialize
#     proxy_pool = ProxyPool("127.0.0.1")
#     wallet_manager = WalletManager(WALLETS_DIR)
#     astherus = AstherusBinding(proxy_pool, wallet_manager)
    
#     # 批量查询空投
#     results = astherus.batch_check_airdrops(
#         start_index=0,  # 从第一个钱包开始
#         end_index=10    # 查询前10个钱包
#     )
    
#     # 保存结果
#     output_data = {
#         "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
#         "total_wallets": len(results),
#         "successful_queries": len([r for r in results.values() if r is not None]),
#         "results": results
#     }
    
#     with open(OUTPUT_FILE, 'w') as f:
#         json.dump(output_data, f, indent=2)
        
#     logger.info(f"空投查询结果已保存至: {OUTPUT_FILE}")

# if __name__ == "__main__":
#     check_all_balances()

def test_sell_and_withdraw():
    """测试批量登录、卖出ASTER并提款USDT"""
    import json
    from datetime import datetime
    
    # proxy_pool = ProxyPool("127.0.0.1")
    WALLETS_DIR = "../usdf-keys"  # 钱包JSON文件所在目录
    
    wallet_manager = WalletManager(WALLETS_DIR)
    astherus = AstherusBinding(None, wallet_manager)
    
    # 保存结果的列表
    results = []
    
    # 遍历所有钱包
    for i, wallet in enumerate(wallet_manager.wallets):
        # if i < 198:
        #     continue  # 只处理51-55号钱包，测试用
        try:
            address = wallet['evm']
            private_key = wallet['privateKey']
            
            logger.info(f"\n处理钱包 {i+1}/{len(wallet_manager.wallets)}: {address}")
            
            # 1. 先登录
            if not astherus.airdrop_login_process(address, private_key, i):
                logger.error(f"钱包 {address} 登录失败")
                continue
                
            # 2. 检查余额
            balance_info = astherus.get_balance()
            if not balance_info or not balance_info.get('data'):
                logger.error(f"获取余额失败")
                delay = random.uniform(10, 20)
                logger.info(f"等待 {delay:.1f} 秒后处理下一个钱包...")
                time.sleep(delay)
                continue

            # 检查是否有ASTER需要卖出
            sell_result = None  # 初始化sell_result变量
            aster = next((x for x in balance_info['data'] if x['asset'] == 'ASTER'), None)
            if aster and float(aster['free']) > 0.01:
                # 有ASTER，需要先卖出
                logger.info(f"发现ASTER余额: {aster['free']}，准备卖出")
                sell_result = astherus.check_and_sell_aster(address)
                if not sell_result:
                    logger.error("卖出ASTER失败")
                    continue
                # 更新余额信息
                balance_info = sell_result['after_balance']

            # 3. 检查USDT余额并提款
            usdt = next((x for x in balance_info['data'] if x['asset'] == 'USDT'), None)
            if not usdt or float(usdt['free']) <= 0.2:  # 保留0.2 USDT作为手续费
                logger.info(f"USDT余额不足: {usdt['free'] if usdt else 0}")
                continue

            # 提款金额是余额减去0.1(手续费)
            withdraw_amount = f"{float(usdt['free']) - 0.1:.2f}"
            logger.info(f"准备提款 {withdraw_amount} USDT")
            withdraw_result = astherus.withdraw_usdt(private_key, address, withdraw_amount)

            result_entry = {
                "address": address,
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "initial_balance": balance_info,
                "sell_result": sell_result if aster and float(aster['free']) > 0.01 else None,
                "withdraw_amount": withdraw_amount,
                "withdraw_result": withdraw_result,
                "success": bool(withdraw_result)
            }
            results.append(result_entry)
            
            if sell_result:
                logger.success(f"钱包 {address} 卖出成功")
                # 输出卖出前后的ASTER和USDT余额
                try:
                    before_aster = next((x for x in sell_result['before_balance']['data'] if x['asset'] == 'ASTER'), None)
                    before_usdt = next((x for x in sell_result['before_balance']['data'] if x['asset'] == 'USDT'), None)
                    after_aster = next((x for x in sell_result['after_balance']['data'] if x['asset'] == 'ASTER'), None)
                    after_usdt = next((x for x in sell_result['after_balance']['data'] if x['asset'] == 'USDT'), None)
                    
                    logger.info(f"卖出前: ASTER={before_aster['free'] if before_aster else 0} USDT={before_usdt['free'] if before_usdt else 0}")
                    logger.info(f"卖出后: ASTER={after_aster['free'] if after_aster else 0} USDT={after_usdt['free'] if after_usdt else 0}")
                except Exception as e:
                    logger.error(f"解析余额信息失败: {str(e)}")
            else:
                logger.warning(f"钱包 {address} 没有足够的ASTER或卖出失败")
            
            # 保存当前进度
            result_file = f"aster_sell_results_{datetime.now().strftime('%Y%m%d')}.json"
            with open(result_file, 'w', encoding='utf-8') as f:
                json.dump(results, f, indent=2, ensure_ascii=False)
            
        except Exception as e:
            logger.error(f"处理钱包 {i+1} 时出错: {str(e)}")
        
        # 添加间隔，避免请求过于频繁
        if i < len(wallet_manager.wallets) - 1:
            delay = random.uniform(10, 20)
            logger.info(f"等待 {delay:.1f} 秒后处理下一个钱包...")
            time.sleep(delay)
    
    # 统计结果
    total = len(results)
    successful = len([r for r in results if r['success']])
    
    # 输出统计信息
    logger.info(f"\n=== ASTER卖出统计 ===")
    logger.info(f"总处理钱包数: {total}")
    logger.info(f"成功卖出: {successful}")
    logger.info(f"失败数量: {total - successful}")
    
    # 保存最终结果
    result_file = f"aster_sell_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    final_data = {
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "statistics": {
            "total_processed": total,
            "successful_sells": successful,
            "failed_sells": total - successful
        },
        "details": results
    }
    
    with open(result_file, 'w', encoding='utf-8') as f:
        json.dump(final_data, f, indent=2, ensure_ascii=False)
        
    logger.info(f"完整卖出结果已保存至: {result_file}")
    
    return results

def collect_all_token():
    """测试批量登录、卖出ASTER并提款USDT"""
    import json
    from datetime import datetime
    
    # proxy_pool = ProxyPool("127.0.0.1")
    WALLETS_DIR = "../usdf-keys"  # 钱包JSON文件所在目录

    wallet_manager = WalletManager(WALLETS_DIR)
    astherus = AstherusBinding(None, wallet_manager)

    # 处理所有钱包
    astherus.test_collect_all_tokens(start_index=190, end_index=None)

if __name__ == "__main__":
    # 取消注释下面这行来运行空投查询测试
    # test_airdrop_check()
    
    # 取消注释下面这行来运行ASTER卖出和提款测试
    # test_sell_and_withdraw()
    collect_all_token()
