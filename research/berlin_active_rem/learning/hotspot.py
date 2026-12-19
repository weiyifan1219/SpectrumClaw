"""Neural correction to spherical spreading, calibrated from training streets only."""
import numpy as np
import torch
from torch import nn
from dataset.splits import LAYOUTS_PER_SPLIT, TEST_BLOCKS, TRAIN_BLOCKS, VAL_BLOCKS, split_of
from online.policy import SCALE

class Channel(nn.Module):
    def __init__(self):
        super().__init__()
        self.layers=nn.Sequential(nn.Linear(12,48),nn.SiLU(),nn.Linear(48,48),nn.SiLU(),nn.Linear(48,32),nn.SiLU(),nn.Linear(32,3))
    def forward(self,x):
        return self.layers(x)*6

def channel_features(q,source,h):
    # Coordinates are z,y,x measured from the lower corner of the volume.
    delta=source-q
    d=(delta.square().sum(-1)+.9).sqrt()
    u=torch.arange(1,49,device=q.device)/49
    y=((q[:,1:2]+delta[:,1:2]*u)/SCALE[1]).long().clamp(0,63)
    x=((q[:,2:3]+delta[:,2:3]*u)/SCALE[2]).long().clamp(0,63)
    excess=h[y,x]-q[:,:1]-delta[:,:1]*u
    mx=excess.amax(1)
    obstruct=excess>0
    feat=torch.stack([d.log()/5,d/100,q[:,0]/50,source[:,0]/30,delta[:,0]/d,
        mx.clamp(-12,12)/10,(mx>0).float(),obstruct.float().mean(1),
        excess[:,:12].amax(1).clamp(-12,12)/10,excess[:,12:36].amax(1).clamp(-12,12)/10,
        excess[:,36:].amax(1).clamp(-12,12)/10,((obstruct[:,1:]!=obstruct[:,:-1]).float().sum(1))/5],1)
    return feat,-20*d.log10()

def load_channel():
    model=Channel()
    model.load_state_dict(torch.load('checkpoints/channel.pt',weights_only=True,map_location='cpu'))
    return model.cuda().eval().requires_grad_(False)

def train():
    torch.manual_seed(233)
    rng=np.random.default_rng(233)
    train_records=[]
    val_records=[]
    for i in TRAIN_BLOCKS + VAL_BLOCKS:
        assert i not in TEST_BLOCKS, f"Test block {i} must NEVER enter Channel training!"
        root=f'dataset/block{i}/'
        h=torch.tensor(np.load(root+'geo.npz')['H'],device='cuda',dtype=torch.float32)
        n_lay = LAYOUTS_PER_SPLIT[split_of(i)]
        for lid in range(n_lay):
            a=np.load(f'{root}layout{lid}.npz')
            w=a['watts']
            for j,src in enumerate(a['tx']):
                valid=(w[:,j]>0).all(0)&((np.arange(64)[:,None,None]+.5)*SCALE[0]>h.cpu().numpy())
                p=np.argwhere(valid)
                low=p[p[:,0]<18]
                r=np.concatenate([p[rng.integers(len(p),size=4000)],low[rng.integers(len(low),size=4000)]])
                q=torch.tensor((r+.5)*SCALE,device='cuda',dtype=torch.float32)
                source=torch.tensor(src[::-1]+np.array([0,75,75]),device='cuda',dtype=torch.float32)
                f,decay=channel_features(q,source.expand_as(q),h)
                att=torch.tensor(10*np.log10(w[:,j][:,*r.T].T),device='cuda')
                fs=torch.tensor(-20*np.log10(4*np.pi*np.array([700,2600,4900])/299.792458),device='cuda',dtype=torch.float32)
                rec = torch.cat([f,att-decay[:,None]-fs],1)
                if i in TRAIN_BLOCKS:
                    train_records.append(rec)
                else:
                    val_records.append(rec)
    data=torch.cat(train_records);val=torch.cat(val_records)
    print(f"[Channel] train_vols={len(train_records)} ({len(data)} pts) val_vols={len(val_records)} ({len(val)} pts)", flush=True)
    model=Channel().cuda()
    opt=torch.optim.AdamW(model.parameters(),lr=.003)
    best=np.inf
    for step in range(3600):
        b=data[torch.randint(len(data),(2048,),device='cuda')]
        err=model(b[:,:12])-b[:,12:]
        loss=torch.sqrt(err.square()+1).mean()
        opt.zero_grad();loss.backward();opt.step()
        if step%300==299:
            with torch.no_grad():
                score=(model(val[:,:12])-val[:,12:]).square().mean().sqrt().item()
            print(step+1,score,flush=True)
            if score<best:
                best=score
                torch.save(model.state_dict(),'checkpoints/channel.pt')
if __name__=='__main__':train()
