"""Shared metric GP trend and learned local residual. No emitter labels."""
from pathlib import Path
import numpy as np
from scipy.ndimage import maximum_filter,uniform_filter
import torch
from torch import nn
from dataset.build import block
from dataset.splits import TEST_BLOCKS, TRAIN_BLOCKS, VAL_BLOCKS

TRAIN = TRAIN_BLOCKS


def xyz(indices):
    return (np.asarray(indices) + 0.5) * np.array([100, 150, 150]) / 64

def geometry(folder):
    h=np.load(folder/'geo.npz')['H']
    grid=np.indices((64,64,64)).reshape(3,-1).T
    coords=xyz(grid).reshape(64,64,64,3)
    z=coords[...,0]
    roof=np.broadcast_to(h,z.shape)
    fields=[coords,roof[...,None]]
    for size in [5,15,31]:
        local=np.broadcast_to(maximum_filter(h,size=size),z.shape)
        fields.extend([np.maximum(local-z,0)[...,None],uniform_filter((roof>z).astype(float),size=(1,size,size))[...,None]*20])
    return np.concatenate(fields,axis=-1).astype('f')

class Detail(nn.Module):
    def __init__(self):
        super().__init__()
        self.key=nn.Sequential(nn.Linear(12,32),nn.SiLU(),nn.Linear(32,16))
        self.head=nn.Sequential(nn.Linear(32,64),nn.SiLU(),nn.Linear(64,48),nn.SiLU(),nn.Linear(48,4))

    def forward(self,p,v,q):
        valid=v.isfinite().all(-1,keepdim=True)
        v=v.masked_fill(~valid,0.)
        mean=v.sum(1,keepdim=True)/valid.sum(1,keepdim=True).clamp_min(1)
        v=torch.where(valid,v,mean)
        # Matern trend. Shorter correlation below rooftops with extra height coordinate.
        def embed(t):
            return torch.cat([t[...,:3],(26-t[...,0:1]).relu()*1.5],-1)
        def cov(a,b):
            d=torch.cdist(embed(a),embed(b))/32
            return (1+d)*torch.exp(-d)
        nugget=.006+.12*torch.sigmoid((24-p[...,0])/2)+1e4*(~valid[...,0]).float()
        mat=cov(p,p)+torch.diag_embed(nugget)
        alpha=torch.linalg.solve_ex(mat,v-mean).result
        trend=mean+cov(q,p)@alpha
        delta=p[:,None,:,:3]-q[:,:,None,:3]
        d=delta.square().sum(-1,keepdim=True).clamp_min(.1).sqrt()
        rel=(v-mean)/10
        def expand(t):return t[:,None].expand(-1,q.shape[1],-1,-1)
        pair=torch.cat([delta/d,delta[...,0:1]/30,d.log1p()/4,d/90,expand(rel),expand(alpha.clamp(-150,150)/40)],-1)
        h=self.key(pair)
        w=(h[...,:3]-2*d.log1p()).masked_fill(~valid[:,None],-1e6).softmax(2)
        local=(w*v[:,None]).sum(2)
        latent=(w.mean(-1,keepdim=True)*h[...,3:]).sum(2)
        spread=(w*((v[:,None]-local[:,:,None])/10).square()).sum(2)
        feat=torch.cat([latent,(local-trend)/10,(trend-mean)/10,spread,d.amin(2)/50,q[:,:,0:1]/40,q[:,:,3:]/20,
                        (q[:,:,0:1]-q[:,:,3:4]).clamp(-20,20)/20],-1)
        out=self.head(feat)
        return trend+out[...,:3]*5,.35+nn.functional.softplus(out[...,3])*4

def cache():
    rng=np.random.default_rng(344)
    inputs=[];targets=[];n_train=0
    for i in TRAIN_BLOCKS + VAL_BLOCKS:
        assert i not in TEST_BLOCKS, f"Test block {i} must NEVER enter Detail training!"
        d,s=block(i)
        grid=geometry(d)
        neighbors=[s.graph[j].indices for j in range(len(s.nodes))]
        paths=[]
        while len(paths)<36:
            u=int(rng.integers(len(s.nodes)));p=[u];seen={u}
            while len(p)<140:
                legal=[v for v in neighbors[u] if v not in seen]
                if not legal:break
                u=legal[rng.integers(len(legal))]
                p.append(u);seen.add(u)
            if len(p)==140:paths.append(p)
        for f in sorted(d.glob('map*.npz')):
            a=np.load(f);rss=a['rss_dbm']
            sites=np.column_stack([grid[tuple(s.nodes.T)],rss[:,*s.nodes.T].T])
            inputs.append(sites[np.array(paths)])
            valid=a['valid_mask'].copy();valid[tuple(s.nodes.T)]=False
            q=np.argwhere(valid)
            low=q[q[:,0]<17]
            p=np.concatenate([q[rng.choice(len(q),6200)],low[rng.choice(len(low),2400)]])
            offset=rng.integers(-4,5,size=p.shape);offset[:,0]=0
            b=np.clip(p+offset,0,63)
            ok=valid[tuple(b.T)]
            pair=np.stack([p[ok],b[ok]],1)[:4096]
            assert len(pair)==4096
            c=pair.reshape(-1,3)
            targets.append(np.column_stack([grid[tuple(c.T)],rss[:,*c.T].T]))
            if i in TRAIN_BLOCKS:
                n_train+=1
        print(i,len(inputs),flush=True)
    return torch.tensor(np.stack(inputs),device='cuda'), torch.tensor(np.stack(targets),device='cuda'), n_train

def train():
    torch.manual_seed(344)
    src,tgt,n_train=cache()
    n_tot=len(src)
    print(f"[Detail] train_maps={n_train} val_maps={n_tot-n_train}", flush=True)
    net=Detail().cuda()
    opt=torch.optim.AdamW(net.parameters(),lr=.002)
    steps=5000
    sched=torch.optim.lr_scheduler.CosineAnnealingLR(opt,steps,eta_min=.0002)
    best=1e6
    def batch(n,val=False):
        b=20
        i=torch.randint(n_train,n_tot,(b,),device='cuda') if val else torch.randint(n_train,(b,),device='cuda')
        path=src[i,torch.randint(src.shape[1],(b,),device='cuda'),:n]
        idx=torch.randint(4096,(b,48),device='cuda')*2
        target=tgt[i[:,None],torch.cat([idx,idx+1],1)]
        pred,s=net(path[:,:,:10],path[:,:,10:],target[:,:,:10])
        err=pred-target[:,:,10:]
        grad=(err[:,:48]-err[:,48:]).abs().mean()
        mae=err.abs().mean(-1)
        loss=(mae/s+s.log()+.08*mae+.006*err.square().mean(-1)).mean()+.1*grad
        return torch.stack([loss,err.square().mean()])
    lengths=[13,26,52,78,104,130]
    for step in range(1,steps+1):
        loss=batch(lengths[step%len(lengths)])[0]
        opt.zero_grad();loss.backward();torch.nn.utils.clip_grad_norm_(net.parameters(),2)
        opt.step();sched.step()
        if step%250==0 or step==1:
            with torch.no_grad(),torch.random.fork_rng(devices=[0]):
                torch.manual_seed(828)
                val=torch.stack([batch(n,True) for n in [13,26,52,78,104,130]*4]).mean(0)
                print(step,'validation loss, weighted RMSE',val[0].item(),val[1].sqrt().item(),flush=True)
                if val[0]<best:
                    best=val[0].item()
                    torch.save(net.state_dict(),'checkpoints/detail.pt')

def frozen(device='cpu'):
    net=Detail()
    net.load_state_dict(torch.load('checkpoints/detail.pt',map_location='cpu',weights_only=True))
    return net.eval().requires_grad_(False).to(device)

if __name__=='__main__':train()
