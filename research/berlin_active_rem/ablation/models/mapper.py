"""Point attention with metric coordinates and per-channel shift equivariance."""
import torch
from torch import nn
import numpy as np

class Mapper(nn.Module):
    def __init__(self,urban=False):
        super().__init__()
        self.embed=nn.Sequential(nn.Linear(9,32),nn.SiLU(),nn.Linear(32,32),nn.SiLU(),nn.Linear(32,12))
        self.decode=nn.Sequential(nn.Linear(18 if urban else 16,48),nn.SiLU(),nn.Linear(48,32),nn.SiLU(),nn.Linear(32,4))

    def forward(self,p,v,q):
        # p and q are [batch, points, (z,y,x)] in metres.
        mask=v.isfinite().all(-1,keepdim=True)
        mean=v.nan_to_num().masked_fill(~mask,0).sum(1,keepdim=True)/mask.sum(1,keepdim=True).clamp_min(1)
        v=torch.where(mask,v,mean)
        delta=p[:,None,:,:3]-q[:,:,None,:3]
        d=delta.square().sum(-1).clamp_min(.01).sqrt()
        unit=delta/d[...,None]
        rel=(v-v.mean(1,keepdim=True))/10
        r=rel[:,None].expand(-1,q.size(1),-1,-1)
        logd=torch.log1p(d)
        inp=torch.cat([unit,delta[...,0:1]/30,logd[...,None]/4,d[...,None]/80,r],-1)
        h=self.embed(inp)
        weights=(h[...,:3]-2*logd[...,None]).masked_fill(~mask[:,None],-1e6).softmax(2)
        base=(weights*v[:,None]).sum(2)
        latent=(weights.mean(-1,keepdim=True)*h[...,3:]).sum(2)
        diff=(v[:,None]-base[:,:,None])/10
        spread=(weights*diff.square()).sum(2)
        features=torch.cat([latent,spread,(base-v.mean(1,keepdim=True))/10,logd.amin(2,keepdim=True)/4],-1)
        if q.size(-1)==4:
            features=torch.cat([features,q[:,:,[0,3]]/30],-1)
        out=self.decode(features)
        return base+out[...,:3]*5, .5+torch.nn.functional.softplus(out[...,3])*4

def load_mapper(device='cuda'):
    m=Mapper()
    m.load_state_dict(torch.load('checkpoints/mapper.pt',weights_only=True,map_location='cpu'))
    return m.eval().to(device).requires_grad_(False)

def xyz(indices):
    return (np.asarray(indices)+.5)*np.array([100,150,150])/64
