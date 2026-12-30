"""大模型架构：Transformer用于量化因子预测和市场建模。"""
from __future__ import annotations

import math
from typing import Optional

import torch
import torch.nn as nn
import torch.nn.functional as F


class PositionalEncoding(nn.Module):
    """时序位置编码：支持日期索引和相对位置。"""
    
    def __init__(self, d_model: int, max_len: int = 5000, dropout: float = 0.1):
        super().__init__()
        self.dropout = nn.Dropout(p=dropout)
        
        position = torch.arange(max_len).unsqueeze(1)
        div_term = torch.exp(torch.arange(0, d_model, 2) * (-math.log(10000.0) / d_model))
        pe = torch.zeros(max_len, 1, d_model)
        pe[:, 0, 0::2] = torch.sin(position * div_term)
        pe[:, 0, 1::2] = torch.cos(position * div_term)
        self.register_buffer('pe', pe)
    
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """
        Args:
            x: Tensor, shape [seq_len, batch_size, embedding_dim]
        """
        x = x + self.pe[:x.size(0)]
        return self.dropout(x)


class QuantFactorTransformer(nn.Module):
    """量化因子Transformer：输入多因子时序，输出未来收益预测。
    
    架构：
    - 因子嵌入层：将50维因子映射到高维表示
    - Transformer编码器：捕捉时序依赖和因子交互
    - 预测头：输出未来N日收益预测
    """
    
    def __init__(
        self,
        n_factors: int = 50,
        d_model: int = 512,
        nhead: int = 8,
        num_encoder_layers: int = 6,
        dim_feedforward: int = 2048,
        dropout: float = 0.1,
        seq_len: int = 60,
        pred_horizon: int = 20,
        n_stocks: int = 4000,
    ):
        super().__init__()
        
        self.n_factors = n_factors
        self.d_model = d_model
        self.seq_len = seq_len
        self.pred_horizon = pred_horizon
        self.n_stocks = n_stocks
        
        # 因子嵌入：将原始因子值映射到高维空间
        self.factor_embedding = nn.Sequential(
            nn.Linear(n_factors, d_model),
            nn.LayerNorm(d_model),
            nn.ReLU(),
            nn.Dropout(dropout)
        )
        
        # 位置编码
        self.pos_encoder = PositionalEncoding(d_model, max_len=seq_len * 2, dropout=dropout)
        
        # Transformer编码器
        encoder_layers = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=nhead,
            dim_feedforward=dim_feedforward,
            dropout=dropout,
            activation='gelu',
            batch_first=False,
            norm_first=True
        )
        self.transformer_encoder = nn.TransformerEncoder(
            encoder_layers,
            num_layers=num_encoder_layers,
            norm=nn.LayerNorm(d_model)
        )
        
        # 预测头：多任务输出
        self.predictor = nn.Sequential(
            nn.Linear(d_model, dim_feedforward),
            nn.LayerNorm(dim_feedforward),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(dim_feedforward, dim_feedforward // 2),
            nn.LayerNorm(dim_feedforward // 2),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(dim_feedforward // 2, pred_horizon)
        )
        
        # 当前前向未使用该参数，保留检查点键但不参与DDP梯度归约。
        self.market_embedding = nn.Parameter(torch.randn(1, 1, d_model), requires_grad=False)
        
        self._init_weights()
    
    def _init_weights(self):
        """Xavier初始化。"""
        for p in self.parameters():
            if p.dim() > 1:
                nn.init.xavier_uniform_(p)
    
    def forward(
        self,
        factor_seq: torch.Tensor,
        mask: Optional[torch.Tensor] = None,
        src_key_padding_mask: Optional[torch.Tensor] = None
    ) -> torch.Tensor:
        """
        Args:
            factor_seq: [batch_size, seq_len, n_factors] 因子时序
            mask: [seq_len, seq_len] 注意力掩码（因果掩码）
            src_key_padding_mask: [batch_size, seq_len] padding掩码
        
        Returns:
            predictions: [batch_size, pred_horizon] 未来收益预测
        """
        batch_size, seq_len, _ = factor_seq.shape
        
        # 因子嵌入 [batch, seq, n_factors] -> [batch, seq, d_model]
        embedded = self.factor_embedding(factor_seq)
        
        # 转置为Transformer格式 [seq, batch, d_model]
        embedded = embedded.transpose(0, 1)
        
        # 位置编码
        embedded = self.pos_encoder(embedded)
        
        # Transformer编码
        encoded = self.transformer_encoder(
            embedded,
            mask=mask,
            src_key_padding_mask=src_key_padding_mask
        )
        
        # 使用最后一个时间步的表示 [batch, d_model]
        last_hidden = encoded[-1]
        
        # 预测未来收益 [batch, pred_horizon]
        predictions = self.predictor(last_hidden)
        
        return predictions
    
    def generate_square_subsequent_mask(self, sz: int) -> torch.Tensor:
        """生成因果掩码（防止未来信息泄露）。"""
        mask = (torch.triu(torch.ones(sz, sz)) == 1).transpose(0, 1)
        mask = mask.float().masked_fill(mask == 0, float('-inf')).masked_fill(mask == 1, float(0.0))
        return mask


class QuantFactorLSTM(nn.Module):
    """LSTM基线模型：用于对比Transformer��能。"""
    
    def __init__(
        self,
        n_factors: int = 50,
        hidden_size: int = 256,
        num_layers: int = 3,
        dropout: float = 0.1,
        pred_horizon: int = 20,
        bidirectional: bool = False
    ):
        super().__init__()
        
        self.n_factors = n_factors
        self.hidden_size = hidden_size
        self.num_layers = num_layers
        self.bidirectional = bidirectional
        
        # LSTM层
        self.lstm = nn.LSTM(
            input_size=n_factors,
            hidden_size=hidden_size,
            num_layers=num_layers,
            dropout=dropout if num_layers > 1 else 0,
            batch_first=True,
            bidirectional=bidirectional
        )
        
        # 预测头
        lstm_output_size = hidden_size * 2 if bidirectional else hidden_size
        self.predictor = nn.Sequential(
            nn.Linear(lstm_output_size, hidden_size),
            nn.LayerNorm(hidden_size),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_size, pred_horizon)
        )
        
        self._init_weights()
    
    def _init_weights(self):
        for name, param in self.named_parameters():
            if 'weight_ih' in name:
                nn.init.xavier_uniform_(param.data)
            elif 'weight_hh' in name:
                nn.init.orthogonal_(param.data)
            elif 'bias' in name:
                param.data.fill_(0)
    
    def forward(self, factor_seq: torch.Tensor) -> torch.Tensor:
        """
        Args:
            factor_seq: [batch_size, seq_len, n_factors]
        
        Returns:
            predictions: [batch_size, pred_horizon]
        """
        # LSTM前向传播
        lstm_out, (h_n, c_n) = self.lstm(factor_seq)
        
        # 使用最后一个隐藏状态
        if self.bidirectional:
            last_hidden = torch.cat([h_n[-2], h_n[-1]], dim=1)
        else:
            last_hidden = h_n[-1]
        
        # 预测
        predictions = self.predictor(last_hidden)
        
        return predictions


def create_model(
    model_type: str = "transformer",
    n_factors: int = 50,
    **kwargs
) -> nn.Module:
    """模型工厂函数。"""
    if model_type == "transformer":
        return QuantFactorTransformer(n_factors=n_factors, **kwargs)
    elif model_type == "lstm":
        return QuantFactorLSTM(n_factors=n_factors, **kwargs)
    else:
        raise ValueError(f"未知模型类型: {model_type}")


if __name__ == "__main__":
    # 测试模型
    batch_size, seq_len, n_factors = 32, 60, 50
    model = create_model("transformer", n_factors=n_factors, d_model=512, nhead=8, num_encoder_layers=6)
    
    x = torch.randn(batch_size, seq_len, n_factors)
    y_pred = model(x)
    
    print(f"输入形状: {x.shape}")
    print(f"输出形状: {y_pred.shape}")
    print(f"模型参数量: {sum(p.numel() for p in model.parameters()) / 1e6:.2f}M")
